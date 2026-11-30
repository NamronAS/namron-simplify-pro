import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import app.main as main
from app.state_store import GatewayStateStore


class SystemDeviceRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._original_get_devices = main.ha.get_devices
        self._original_get_areas = main.ha.get_areas
        self._original_update_device = main.ha.update_device
        self._original_remove_device_config_entry = main.ha.remove_device_config_entry
        self._original_state_store = main.state_store

        # Icon overrides are gateway-owned state (`system_device_icons`) - route through a
        # throwaway on-disk store, same as test_floors_rooms.py, instead of touching the
        # process-wide default (which would leak icon writes across test runs and points at
        # a path (`/app/data/gateway.db`) that doesn't exist outside the gateway's container).
        self._tmp_dir = tempfile.TemporaryDirectory()
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        main.ha.get_devices = self._original_get_devices
        main.ha.get_areas = self._original_get_areas
        main.ha.update_device = self._original_update_device
        main.ha.remove_device_config_entry = self._original_remove_device_config_entry
        main.state_store = self._original_state_store
        self._tmp_dir.cleanup()

    async def test_get_system_device_returns_matching_device(self):
        main.ha.get_devices = AsyncMock(
            return_value=[
                {
                    "id": "dev-1",
                    "name": "Living Room",
                    "entities": [{"entity_id": "light.lamp"}],
                },
                {
                    "id": "dev-2",
                    "name": "Kitchen",
                    "entities": [{"entity_id": "switch.kitchen"}],
                },
            ]
        )

        result = await main.get_system_device("system-primary", "dev-2", user="admin")

        self.assertEqual(result["id"], "dev-2")
        self.assertEqual(result["name"], "Kitchen")

    async def test_get_system_device_strips_internal_entities_field(self):
        # `entities` (raw HA entity_id/platform/attributes) is only needed internally to
        # build capabilities_obj and resolve capability writes - the app-facing response
        # should never see it. See docs/api/capability-model-proposal.md in the app repo.
        main.ha.get_devices = AsyncMock(
            return_value=[
                {"id": "dev-1", "name": "Living Room", "entities": [{"entity_id": "light.lamp"}]},
            ]
        )

        result = await main.get_system_device("system-primary", "dev-1", user="admin")

        self.assertNotIn("entities", result)

    async def test_get_system_device_strips_internal_config_entries_field(self):
        main.ha.get_devices = AsyncMock(
            return_value=[{"id": "dev-1", "name": "Living Room", "_config_entries": ["entry-1"]}]
        )

        result = await main.get_system_device("system-primary", "dev-1", user="admin")

        self.assertNotIn("_config_entries", result)

    async def test_get_system_devices_strips_internal_entities_field(self):
        main.ha.get_devices = AsyncMock(
            return_value=[
                {"id": "dev-1", "name": "Living Room", "entities": [{"entity_id": "light.lamp"}]},
            ]
        )

        result = await main.get_system_devices("system-primary", user="admin")

        self.assertEqual(result[0]["id"], "dev-1")
        self.assertNotIn("entities", result[0])

    async def test_get_system_device_raises_404_for_unknown_device(self):
        main.ha.get_devices = AsyncMock(return_value=[])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.get_system_device("system-primary", "missing", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Device not found")

    async def test_get_system_device_has_no_icon_by_default(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])

        result = await main.get_system_device("system-primary", "dev-1", user="admin")

        self.assertIsNone(result["icon"])

    # -- PATCH ----------------------------------------------------------------------------

    async def test_patch_system_device_renames_via_ha_device_registry(self):
        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "name_by_user": None}],
                [{"id": "dev-1", "name": "Living Room", "name_by_user": "Stuelampe"}],
            ]
        )
        main.ha.update_device = AsyncMock(return_value={})

        result = await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(name="Stuelampe"), user="admin"
        )

        main.ha.update_device.assert_awaited_once_with("dev-1", {"name_by_user": "Stuelampe"})
        self.assertEqual(result["name_by_user"], "Stuelampe")

    async def test_patch_system_device_rejects_empty_name(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_device(
                "system-primary", "dev-1", main.PatchDeviceRequest(name="   "), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_patch_system_device_returns_404_for_unknown_device(self):
        main.ha.get_devices = AsyncMock(return_value=[])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_device(
                "system-primary", "missing", main.PatchDeviceRequest(name="Ny"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_patch_system_device_validates_area_id_exists(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])
        main.ha.get_areas = AsyncMock(return_value=[])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_device(
                "system-primary", "dev-1", main.PatchDeviceRequest(area_id="room-1"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.detail, "Room not found")

    async def test_patch_system_device_moves_room_via_ha_device_registry(self):
        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "area_id": None}],
                [{"id": "dev-1", "name": "Living Room", "area_id": "room-1"}],
            ]
        )
        main.ha.get_areas = AsyncMock(return_value=[{"area_id": "room-1", "name": "Stue"}])
        main.ha.update_device = AsyncMock(return_value={})

        result = await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(area_id="room-1"), user="admin"
        )

        main.ha.update_device.assert_awaited_once_with("dev-1", {"area_id": "room-1"})
        self.assertEqual(result["area_id"], "room-1")

    async def test_patch_system_device_null_area_id_clears_room_assignment(self):
        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "area_id": "room-1"}],
                [{"id": "dev-1", "name": "Living Room", "area_id": None}],
            ]
        )
        main.ha.update_device = AsyncMock(return_value={})

        await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(area_id=None), user="admin"
        )

        main.ha.update_device.assert_awaited_once_with("dev-1", {"area_id": None})

    async def test_patch_system_device_sets_icon_override_without_calling_ha(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])
        main.ha.update_device = AsyncMock(return_value={})

        result = await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(icon="mdi:lightbulb"), user="admin"
        )

        main.ha.update_device.assert_not_awaited()
        self.assertEqual(result["icon"], "mdi:lightbulb")

        # Persisted, not just echoed back on this one response.
        refetched = await main.get_system_device("system-primary", "dev-1", user="admin")
        self.assertEqual(refetched["icon"], "mdi:lightbulb")

    async def test_patch_system_device_clears_icon_override_with_null(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])
        await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(icon="mdi:lightbulb"), user="admin"
        )

        result = await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(icon=None), user="admin"
        )

        self.assertIsNone(result["icon"])

    # -- DELETE -----------------------------------------------------------------------------

    async def test_delete_system_device_removes_via_config_entries(self):
        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "_config_entries": ["entry-1", "entry-2"]}],
                [],
            ]
        )
        main.ha.remove_device_config_entry = AsyncMock(return_value=None)

        result = await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(result, {"deleted": True})
        self.assertEqual(main.ha.remove_device_config_entry.await_count, 2)

    async def test_delete_system_device_without_config_entries_returns_400(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_delete_system_device_returns_400_when_ha_declines(self):
        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "_config_entries": ["entry-1"]}],
                # HA refused the unlink, so the device (still owning that entry) is still there.
                [{"id": "dev-1", "name": "Living Room", "_config_entries": ["entry-1"]}],
            ]
        )
        main.ha.remove_device_config_entry = AsyncMock(
            side_effect=main.ha.HACommandError("not_supported")
        )

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("not_supported", ctx.exception.detail)

    async def test_delete_system_device_returns_404_for_unknown_device(self):
        main.ha.get_devices = AsyncMock(return_value=[])

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_device("system-primary", "missing", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_system_device_clears_icon_override_on_success(self):
        main.ha.get_devices = AsyncMock(return_value=[{"id": "dev-1", "name": "Living Room"}])
        await main.patch_system_device(
            "system-primary", "dev-1", main.PatchDeviceRequest(icon="mdi:lightbulb"), user="admin"
        )
        self.assertEqual(main.state_store.list_device_icons("system-primary"), {"dev-1": "mdi:lightbulb"})

        main.ha.get_devices = AsyncMock(
            side_effect=[
                [{"id": "dev-1", "name": "Living Room", "_config_entries": ["entry-1"]}],
                [],
            ]
        )
        main.ha.remove_device_config_entry = AsyncMock(return_value=None)

        await main.delete_system_device("system-primary", "dev-1", user="admin")

        self.assertEqual(main.state_store.list_device_icons("system-primary"), {})


if __name__ == "__main__":
    unittest.main()
