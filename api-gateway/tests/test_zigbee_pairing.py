import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import HTTPException

import app.ha_client as ha
import app.main as main
from app import accounts
from app.state_store import GatewayStateStore
from app.zigbee_pairing import ZigbeePairingError, ZigbeePairingManager

IEEE = "a4:c1:38:00:00:00:00:01"


class FakeZha:
    """Spiller rollen til `ha.zha_permit_events`: testen putter ZHA-hendelser i en kø."""

    def __init__(self, start_error: Exception | None = None, never_start: bool = False) -> None:
        self.queue: asyncio.Queue = asyncio.Queue()
        self.durations: list[float] = []
        self.closed = 0
        self.start_error = start_error
        self.never_start = never_start

    async def events(self, duration: float):
        self.durations.append(duration)
        if self.start_error:
            raise self.start_error
        if self.never_start:
            await asyncio.sleep(3600)
        yield {"type": "permit_started"}
        while True:
            event = await self.queue.get()
            if event is None:
                return
            yield event

    async def close(self) -> None:
        self.closed += 1

    async def emit(self, event_type: str, **info) -> None:
        await self.queue.put({"type": event_type, "device_info": {"ieee": IEEE, **info}})
        await asyncio.sleep(0.01)


def _manager(fake: FakeZha, **kwargs) -> ZigbeePairingManager:
    return ZigbeePairingManager(event_source=fake.events, closer=fake.close, **kwargs)


class ZigbeePairingManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_device_progresses_from_joined_to_ready(self):
        fake = FakeZha()
        manager = _manager(fake)
        session = await manager.start(60, started_by="owner", known_device_ids={"old-dev"})
        self.assertEqual(session["state"], "open")
        self.assertGreater(session["remaining_seconds"], 0)

        await fake.emit("device_joined", nwk=0x1234, pairing_status="PAIRED")
        self.assertEqual(manager.snapshot()["devices"][0]["status"], "joined")

        await fake.emit(
            "raw_device_initialized", manufacturer="NamronAS", model="4512791", pairing_status="INTERVIEW_COMPLETE"
        )
        device = manager.snapshot()["devices"][0]
        self.assertEqual((device["status"], device["manufacturer"], device["model"]), ("identified", "NamronAS", "4512791"))

        await fake.emit(
            "device_fully_initialized",
            manufacturer="NamronAS",
            model="Simplify Smart puck dimmer",
            device_reg_id="new-dev",
            pairing_status="INITIALIZED",
        )
        device = manager.snapshot()["devices"][0]
        self.assertEqual(device["status"], "ready")
        self.assertEqual(device["device_id"], "new-dev")
        self.assertEqual(device["model"], "Simplify Smart puck dimmer")
        self.assertFalse(device["already_known"])
        await manager.stop()

    async def test_rejoin_of_existing_device_is_flagged_already_known(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner", known_device_ids={"old-dev"})
        await fake.emit("device_fully_initialized", device_reg_id="old-dev")
        self.assertTrue(manager.snapshot()["devices"][0]["already_known"])
        await manager.stop()

    async def test_status_never_goes_backwards(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner")
        await fake.emit("device_fully_initialized", device_reg_id="dev")
        await fake.emit("device_joined")
        self.assertEqual(manager.snapshot()["devices"][0]["status"], "ready")
        await manager.stop()

    async def test_unknown_manufacturer_placeholder_is_ignored(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner")
        await fake.emit("raw_device_initialized", manufacturer="unk_manufacturer", model="unk_model")
        device = manager.snapshot()["devices"][0]
        self.assertIsNone(device["manufacturer"])
        self.assertIsNone(device["model"])
        await manager.stop()

    async def test_log_output_events_are_ignored(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner")
        await fake.queue.put({"type": "log_output", "log_entry": {"message": "x"}})
        await asyncio.sleep(0.01)
        self.assertEqual(manager.snapshot()["devices"], [])
        await manager.stop()

    async def test_start_is_idempotent_while_open(self):
        fake = FakeZha()
        manager = _manager(fake)
        first = await manager.start(60, started_by="owner")
        second = await manager.start(60, started_by="owner")
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(fake.durations), 1)
        await manager.stop()

    async def test_stop_closes_permit_window_on_radio(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner")
        session = await manager.stop()
        self.assertEqual(session["state"], "closed")
        self.assertEqual(session["remaining_seconds"], 0)
        self.assertEqual(fake.closed, 1)

    async def test_stop_without_session_returns_none(self):
        self.assertIsNone(await _manager(FakeZha()).stop())

    async def test_session_closes_when_window_expires_without_pending_devices(self):
        fake = FakeZha()
        manager = _manager(fake, grace_seconds=5)
        await manager.start(0.05, started_by="owner")
        await asyncio.sleep(0.15)
        self.assertEqual(manager.snapshot()["state"], "closed")
        self.assertEqual(fake.closed, 0)  # radioen lukker vinduet selv når duration går ut

    async def test_session_waits_for_pending_interview_after_window_expires(self):
        fake = FakeZha()
        manager = _manager(fake, grace_seconds=0.3)
        await manager.start(0.05, started_by="owner")
        await fake.emit("device_joined")
        await asyncio.sleep(0.1)
        self.assertEqual(manager.snapshot()["state"], "finishing")

        await fake.emit("device_fully_initialized", device_reg_id="dev")
        await asyncio.sleep(0.05)
        snapshot = manager.snapshot()
        self.assertEqual(snapshot["state"], "closed")
        self.assertEqual(snapshot["devices"][0]["status"], "ready")

    async def test_pending_device_gives_up_after_grace(self):
        fake = FakeZha()
        manager = _manager(fake, grace_seconds=0.1)
        await manager.start(0.02, started_by="owner")
        await fake.emit("device_joined")
        await asyncio.sleep(0.25)
        snapshot = manager.snapshot()
        self.assertEqual(snapshot["state"], "closed")
        self.assertEqual(snapshot["devices"][0]["status"], "joined")

    async def test_lost_ha_connection_while_open_marks_failed_and_closes_window(self):
        fake = FakeZha()
        manager = _manager(fake)
        await manager.start(60, started_by="owner")
        await fake.queue.put(None)  # HA lukker WebSocket-en
        await asyncio.sleep(0.05)
        snapshot = manager.snapshot()
        self.assertEqual(snapshot["state"], "failed")
        self.assertIsNotNone(snapshot["error"])
        self.assertEqual(fake.closed, 1)

    async def test_zha_not_set_up_gives_503(self):
        fake = FakeZha(start_error=ha.HACommandError("Unknown command.", code="unknown_command"))
        with self.assertRaises(ZigbeePairingError) as ctx:
            await _manager(fake).start(60, started_by="owner")
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_ha_unreachable_gives_502(self):
        fake = FakeZha(start_error=OSError("connection refused"))
        manager = _manager(fake)
        with self.assertRaises(ZigbeePairingError) as ctx:
            await manager.start(60, started_by="owner")
        self.assertEqual(ctx.exception.status_code, 502)
        self.assertEqual(manager.snapshot()["state"], "failed")

    async def test_coordinator_timeout_gives_504(self):
        fake = FakeZha(never_start=True)
        with self.assertRaises(ZigbeePairingError) as ctx:
            await _manager(fake, start_timeout=0.05).start(60, started_by="owner")
        self.assertEqual(ctx.exception.status_code, 504)

    async def test_can_restart_after_failure(self):
        fake = FakeZha(start_error=OSError("down"))
        manager = _manager(fake)
        with self.assertRaises(ZigbeePairingError):
            await manager.start(60, started_by="owner")
        fake.start_error = None
        session = await manager.start(60, started_by="owner")
        self.assertEqual(session["state"], "open")
        await manager.stop()


def _account(role: str = "admin", is_owner: bool = False, permissions: list[str] | None = None):
    return accounts.AccountSummary(
        id="acc-1",
        display_name="Test",
        role=role,
        is_owner=is_owner,
        credential_type="pin",
        account_type="local",
        permissions=permissions or [],
    )


class ZigbeePairingRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._original_get_devices = main.ha.get_devices
        self._original_manager = main.pairing_manager
        self._original_state_store = main.state_store
        self._tmp_dir = tempfile.TemporaryDirectory()
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))
        self.fake = FakeZha()
        main.pairing_manager = _manager(self.fake)
        main.ha.get_devices = AsyncMock(
            return_value=[
                {"id": "old-dev", "name": "Stue", "entities": [{"entity_id": "light.stue"}], "_config_entries": ["e"]},
            ]
        )

    async def asyncTearDown(self) -> None:
        await main.pairing_manager.stop()
        main.ha.get_devices = self._original_get_devices
        main.pairing_manager = self._original_manager
        main.state_store = self._original_state_store
        self._tmp_dir.cleanup()

    async def test_child_account_cannot_start_pairing(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.start_zigbee_pairing("system-primary", _account(role="child"), None)
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(self.fake.durations, [])

    async def test_devices_manage_permission_allows_pairing(self):
        session = await main.start_zigbee_pairing(
            "system-primary", _account(role="user", permissions=["devices:manage"]), None
        )
        self.assertEqual(session["state"], "open")

    async def test_start_uses_default_duration(self):
        await main.start_zigbee_pairing("system-primary", _account(), None)
        self.assertEqual(self.fake.durations, [120])

    async def test_start_with_custom_duration(self):
        await main.start_zigbee_pairing(
            "system-primary", _account(), main.StartZigbeePairingRequest(duration_seconds=200)
        )
        self.assertEqual(self.fake.durations, [200])

    async def test_duration_is_bounded(self):
        with self.assertRaises(Exception):
            main.StartZigbeePairingRequest(duration_seconds=255)
        with self.assertRaises(Exception):
            main.StartZigbeePairingRequest(duration_seconds=0)

    async def test_zha_missing_maps_to_503(self):
        self.fake.start_error = ha.HACommandError("Unknown command.", code="unknown_command")
        with self.assertRaises(HTTPException) as ctx:
            await main.start_zigbee_pairing("system-primary", _account(), None)
        self.assertEqual(ctx.exception.status_code, 503)

    async def test_get_without_session_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.get_zigbee_pairing("system-primary", _account())
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_ready_device_is_enriched_with_public_device_payload(self):
        await main.start_zigbee_pairing("system-primary", _account(), None)
        main.ha.get_devices = AsyncMock(
            return_value=[
                {"id": "old-dev", "name": "Stue"},
                {"id": "new-dev", "name": "Dimmer", "entities": [{"entity_id": "light.x"}], "_config_entries": ["e"]},
            ]
        )
        await self.fake.emit("device_joined")
        await self.fake.emit("device_fully_initialized", device_reg_id="new-dev")

        session = await main.get_zigbee_pairing("system-primary", _account())

        paired = session["devices"][0]
        self.assertEqual(paired["device"]["id"], "new-dev")
        self.assertEqual(paired["device"]["name"], "Dimmer")
        self.assertNotIn("entities", paired["device"])
        self.assertNotIn("_config_entries", paired["device"])

    async def test_device_not_yet_ready_has_null_device(self):
        await main.start_zigbee_pairing("system-primary", _account(), None)
        await self.fake.emit("device_joined")
        session = await main.get_zigbee_pairing("system-primary", _account())
        self.assertIsNone(session["devices"][0]["device"])

    async def test_stop_returns_closed_session(self):
        await main.start_zigbee_pairing("system-primary", _account(), None)
        session = await main.stop_zigbee_pairing("system-primary", _account())
        self.assertEqual(session["state"], "closed")
        self.assertEqual(self.fake.closed, 1)

    async def test_stop_without_session_returns_idle(self):
        session = await main.stop_zigbee_pairing("system-primary", _account())
        self.assertEqual(session["state"], "idle")

    async def test_unknown_system_is_404(self):
        with self.assertRaises(HTTPException) as ctx:
            await main.start_zigbee_pairing("nope", _account(), None)
        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
