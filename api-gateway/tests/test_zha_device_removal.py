import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import HTTPException

import app.ha_client as ha
import app.main as main
from app.ha_client import build_device_payloads
from app.state_store import GatewayStateStore

IEEE = "b0:c7:de:ff:fe:77:d0:67"


class ZhaIeeeExtractionTests(unittest.TestCase):
    def test_zha_device_gets_internal_ieee(self):
        result = build_device_payloads(
            [{"id": "dev-1", "identifiers": [["zha", IEEE]], "config_entries": ["zha-entry"]}], [], []
        )
        self.assertEqual(result[0]["_zha_ieee"], IEEE)

    def test_non_zha_device_has_no_ieee(self):
        result = build_device_payloads([{"id": "dev-1", "identifiers": [["mqtt", "x"]]}], [], [])
        self.assertIsNone(result[0]["_zha_ieee"])

    def test_public_device_strips_ieee(self):
        self.assertNotIn("_zha_ieee", main._public_device({"id": "dev-1", "_zha_ieee": IEEE}))


class ZhaDeviceRemovalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._originals = {
            name: getattr(main.ha, name)
            for name in ("get_devices", "get_zha_device", "remove_zha_device", "remove_device_config_entry")
        }
        self._original_state_store = main.state_store
        self._original_poll_interval = main.ZHA_REMOVE_POLL_INTERVAL_SECONDS
        main.ZHA_REMOVE_POLL_INTERVAL_SECONDS = 0
        self._tmp_dir = tempfile.TemporaryDirectory()
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

        self.zha_device = {"id": "dev-1", "name": "Dimmer", "_config_entries": ["zha-entry"], "_zha_ieee": IEEE}
        main.ha.get_zha_device = AsyncMock(return_value={"ieee": IEEE, "active_coordinator": False})
        main.ha.remove_zha_device = AsyncMock(return_value=None)
        main.ha.remove_device_config_entry = AsyncMock()

    async def asyncTearDown(self) -> None:
        for name, original in self._originals.items():
            setattr(main.ha, name, original)
        main.state_store = self._original_state_store
        main.ZHA_REMOVE_POLL_INTERVAL_SECONDS = self._original_poll_interval
        self._tmp_dir.cleanup()

    async def test_zha_device_is_removed_via_zha_not_config_entry(self):
        main.ha.get_devices = AsyncMock(side_effect=[[self.zha_device], []])

        result = await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(result, {"deleted": True})
        main.ha.remove_zha_device.assert_awaited_once_with(IEEE)
        main.ha.remove_device_config_entry.assert_not_called()

    async def test_waits_until_ha_has_removed_registry_entry(self):
        main.ha.get_devices = AsyncMock(side_effect=[[self.zha_device], [self.zha_device], [self.zha_device], []])

        result = await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(result, {"deleted": True})
        self.assertEqual(main.ha.get_devices.await_count, 4)

    async def test_still_registered_after_polling_gives_504(self):
        main.ha.get_devices = AsyncMock(return_value=[self.zha_device])

        with self.assertRaises(HTTPException) as ctx:
            await main.delete_system_device("system-primary", "dev-1", user="admin")
        self.assertEqual(ctx.exception.status_code, 504)

    async def test_coordinator_cannot_be_deleted(self):
        main.ha.get_devices = AsyncMock(return_value=[self.zha_device])
        main.ha.get_zha_device = AsyncMock(return_value={"active_coordinator": True})

        with self.assertRaises(HTTPException) as ctx:
            await main.delete_system_device("system-primary", "dev-1", user="admin")
        self.assertEqual(ctx.exception.status_code, 400)
        main.ha.remove_zha_device.assert_not_called()

    async def test_zha_refusal_gives_400(self):
        main.ha.get_devices = AsyncMock(return_value=[self.zha_device])
        main.ha.remove_zha_device = AsyncMock(side_effect=ha.HACommandError("nope", code="home_assistant_error"))

        with self.assertRaises(HTTPException) as ctx:
            await main.delete_system_device("system-primary", "dev-1", user="admin")
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_icon_override_is_cleared(self):
        main.state_store.set_device_icon("system-primary", "dev-1", "lamp")
        main.ha.get_devices = AsyncMock(side_effect=[[self.zha_device], []])

        await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertNotIn("dev-1", main.state_store.list_device_icons("system-primary"))

    async def test_non_zha_device_still_uses_config_entry_removal(self):
        other = {"id": "dev-2", "_config_entries": ["mqtt-entry"], "_zha_ieee": None}
        main.ha.get_devices = AsyncMock(side_effect=[[other], []])

        await main.delete_system_device("system-primary", "dev-2", user="admin")

        main.ha.remove_device_config_entry.assert_awaited_once_with("dev-2", "mqtt-entry")
        main.ha.remove_zha_device.assert_not_called()


if __name__ == "__main__":
    unittest.main()
