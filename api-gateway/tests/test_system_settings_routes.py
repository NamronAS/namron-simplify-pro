import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import app.main as main
from app.network import WifiConnectError
from app.state_store import GatewayStateStore


class UpdateSystemRouteTests(unittest.IsolatedAsyncioTestCase):
    """Dekker "Mitt system"-redigering: gatewayen (SQLite) eier navn/ikon/lokasjon, lokasjon
    (latitude/longitude) synkes i tillegg best-effort til HA. Se docs/api/app_api.md#systems."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        self._original_call_service = main.ha.call_service
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        main.ha.call_service = self._original_call_service
        self._tmp_dir.cleanup()

    async def test_update_name_and_icon_persists_without_touching_ha(self):
        main.ha.call_service = AsyncMock()

        result = await main.update_system(
            "system-primary",
            main.UpdateSystemRequest(name="Hytta", icon="cabin"),
            user="admin",
        )

        self.assertEqual(result.name, "Hytta")
        self.assertEqual(result.icon, "cabin")
        main.ha.call_service.assert_not_called()

    async def test_update_location_pushes_set_location_service_call_to_ha(self):
        main.ha.call_service = AsyncMock()

        result = await main.update_system(
            "system-primary",
            main.UpdateSystemRequest(location_label="Fjellet", latitude=61.0, longitude=8.5),
            user="admin",
        )

        self.assertEqual(result.location_label, "Fjellet")
        self.assertEqual(result.latitude, 61.0)
        self.assertEqual(result.longitude, 8.5)
        main.ha.call_service.assert_awaited_once_with(
            "homeassistant", "set_location", {"latitude": 61.0, "longitude": 8.5}
        )

    async def test_update_location_still_persists_locally_when_ha_sync_fails(self):
        main.ha.call_service = AsyncMock(side_effect=RuntimeError("HA utilgjengelig"))

        result = await main.update_system(
            "system-primary",
            main.UpdateSystemRequest(latitude=59.9, longitude=10.7),
            user="admin",
        )

        self.assertEqual(result.latitude, 59.9)
        self.assertEqual(result.longitude, 10.7)

    async def test_update_unknown_system_raises_404(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.update_system("missing", main.UpdateSystemRequest(name="X"), user="admin")

        self.assertEqual(ctx.exception.status_code, 404)


class SystemNetworkRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        self._original_get_status = main.network.get_status
        self._original_scan = main.network.scan_wifi_networks
        self._original_connect = main.network.connect_wifi
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        main.network.get_status = self._original_get_status
        main.network.scan_wifi_networks = self._original_scan
        main.network.connect_wifi = self._original_connect
        self._tmp_dir.cleanup()

    async def test_get_network_returns_status_from_network_module(self):
        main.network.get_status = AsyncMock(
            return_value={
                "gateway_status": "online",
                "connection_type": "ethernet",
                "ethernet": {"cable_connected": True, "ip_address": "192.168.1.20", "interface": "eth0"},
                "wifi": {"connected": False, "ssid": None, "ip_address": None, "signal_percent": None, "interface": None},
            }
        )

        result = await main.get_system_network("system-primary", user="admin")

        self.assertEqual(result.connection_type, "ethernet")
        self.assertTrue(result.ethernet.cable_connected)
        self.assertFalse(result.wifi.connected)

    async def test_get_network_raises_404_for_unknown_system(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.get_system_network("missing", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_scan_wifi_networks_returns_sorted_list_from_network_module(self):
        main.network.scan_wifi_networks = AsyncMock(
            return_value=[{"ssid": "Namron-Gjest", "signal_percent": 40, "secured": True}]
        )

        result = await main.scan_wifi_networks("system-primary", user="admin")

        self.assertEqual(len(result), 1)
        self.assertEqual(result[0].ssid, "Namron-Gjest")
        self.assertTrue(result[0].secured)

    async def test_connect_wifi_network_success_returns_fresh_status(self):
        main.network.connect_wifi = AsyncMock()
        main.network.get_status = AsyncMock(
            return_value={
                "gateway_status": "online",
                "connection_type": "wifi",
                "ethernet": {"cable_connected": False, "ip_address": None, "interface": None},
                "wifi": {"connected": True, "ssid": "Namron", "ip_address": "192.168.1.30", "signal_percent": 80, "interface": "wlan0"},
            }
        )

        result = await main.connect_wifi_network(
            "system-primary", main.WifiConnectRequest(ssid="Namron", password="hunter2"), user="admin"
        )

        main.network.connect_wifi.assert_awaited_once_with("Namron", "hunter2")
        self.assertTrue(result.wifi.connected)
        self.assertEqual(result.wifi.ssid, "Namron")

    async def test_connect_wifi_network_failure_raises_502_with_nmcli_message(self):
        main.network.connect_wifi = AsyncMock(side_effect=WifiConnectError("Feil passord"))

        with self.assertRaises(main.HTTPException) as ctx:
            await main.connect_wifi_network(
                "system-primary", main.WifiConnectRequest(ssid="Namron", password="wrong"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(ctx.exception.detail, "Feil passord")


if __name__ == "__main__":
    unittest.main()
