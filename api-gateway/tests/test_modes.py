import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import app.main as main
from app.state_store import GatewayStateStore


class SystemModeRouteTests(unittest.IsolatedAsyncioTestCase):
    """Dekker hybrid-designet i main.py: gateway (SQLite) eier CRUD/navn/ikon/rekkefølge,
    HA sin `input_select.simplify_mode` eier AKTIV tilstand for automasjoner. Se
    docs/api/app_api.md#modes."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        self._original_get_mode_state = main.ha.get_mode_state
        self._original_set_mode_state = main.ha.set_mode_state
        self._original_set_mode_options = main.ha.set_mode_options
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        main.ha.get_mode_state = self._original_get_mode_state
        main.ha.set_mode_state = self._original_set_mode_state
        main.ha.set_mode_options = self._original_set_mode_options
        self._tmp_dir.cleanup()

    async def test_get_modes_seeds_defaults_and_falls_back_when_ha_unreachable(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        modes = await main.get_system_modes("system-primary", user="admin")

        self.assertEqual([m.id for m in modes], ["home", "away", "night"])
        self.assertTrue(modes[0].is_active)
        self.assertFalse(modes[0].is_user_defined)

    async def test_get_modes_reflects_active_state_from_ha(self):
        main.ha.get_mode_state = AsyncMock(return_value={"state": "night", "attributes": {}})

        modes = await main.get_system_modes("system-primary", user="admin")

        active = [m for m in modes if m.is_active]
        self.assertEqual([m.id for m in active], ["night"])

    async def test_create_mode_persists_and_syncs_options_to_ha(self):
        main.ha.get_mode_state = AsyncMock(return_value={"state": "home", "attributes": {}})
        main.ha.set_mode_options = AsyncMock()

        created = await main.create_system_mode(
            "system-primary", main.CreateModeRequest(name="Ferie", icon="mdi:beach"), user="admin"
        )

        self.assertEqual(created.name, "Ferie")
        self.assertEqual(created.icon, "mdi:beach")
        self.assertTrue(created.is_user_defined)
        main.ha.set_mode_options.assert_awaited_once()
        synced_ids = main.ha.set_mode_options.call_args.args[0]
        self.assertIn(created.id, synced_ids)
        self.assertEqual(len(synced_ids), 4)  # home/away/night + Ferie

    async def test_create_mode_rejects_empty_name(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        with self.assertRaises(main.HTTPException) as ctx:
            await main.create_system_mode("system-primary", main.CreateModeRequest(name="   "), user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_patch_mode_renames_without_calling_ha(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)
        main.ha.set_mode_options = AsyncMock()

        await main.get_system_modes("system-primary", user="admin")  # seeder standardsettet
        updated = await main.patch_system_mode(
            "system-primary", "home", main.PatchModeRequest(name="Hjemmemodus"), user="admin"
        )

        self.assertEqual(updated.name, "Hjemmemodus")
        main.ha.set_mode_options.assert_not_awaited()

    async def test_patch_mode_returns_404_for_unknown_id(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_mode(
                "system-primary", "missing", main.PatchModeRequest(name="X"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_mode_falls_back_to_new_active_when_active_mode_is_deleted(self):
        main.ha.get_mode_state = AsyncMock(return_value={"state": "home", "attributes": {}})
        main.ha.set_mode_options = AsyncMock()
        main.ha.set_mode_state = AsyncMock()

        remaining = await main.delete_system_mode("system-primary", "home", user="admin")

        self.assertNotIn("home", [m.id for m in remaining])
        self.assertTrue(any(m.is_active for m in remaining))
        main.ha.set_mode_state.assert_awaited()

    async def test_delete_last_remaining_mode_is_rejected(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)
        main.ha.set_mode_options = AsyncMock()
        main.ha.set_mode_state = AsyncMock()

        await main.delete_system_mode("system-primary", "home", user="admin")
        await main.delete_system_mode("system-primary", "away", user="admin")

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_mode("system-primary", "night", user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_reorder_modes_rejects_mismatched_id_set(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        with self.assertRaises(main.HTTPException) as ctx:
            await main.reorder_system_modes(
                "system-primary", main.ReorderModesRequest(mode_ids_ordered=["home", "away"]), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_reorder_modes_applies_new_order(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        reordered = await main.reorder_system_modes(
            "system-primary",
            main.ReorderModesRequest(mode_ids_ordered=["night", "away", "home"]),
            user="admin",
        )

        self.assertEqual([m.id for m in reordered], ["night", "away", "home"])

    async def test_set_system_mode_writes_and_rereads_ha_state(self):
        main.ha.get_mode_state = AsyncMock(
            side_effect=[
                {"state": "home", "attributes": {}},
                {"state": "night", "attributes": {}},
            ]
        )
        main.ha.set_mode_state = AsyncMock()

        result = await main.set_system_mode(
            "system-primary", main.SetSystemModeRequest(mode_id="night"), user="admin"
        )

        self.assertEqual(result.id, "night")
        self.assertTrue(result.is_active)
        main.ha.set_mode_state.assert_awaited_once_with("night")

    async def test_set_system_mode_returns_404_for_unknown_mode(self):
        main.ha.get_mode_state = AsyncMock(return_value=None)

        with self.assertRaises(main.HTTPException) as ctx:
            await main.set_system_mode(
                "system-primary", main.SetSystemModeRequest(mode_id="vacation"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_set_system_mode_returns_502_when_ha_call_fails(self):
        main.ha.get_mode_state = AsyncMock(return_value={"state": "home", "attributes": {}})
        main.ha.set_mode_state = AsyncMock(side_effect=RuntimeError("boom"))

        with self.assertRaises(main.HTTPException) as ctx:
            await main.set_system_mode(
                "system-primary", main.SetSystemModeRequest(mode_id="away"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 502)


if __name__ == "__main__":
    unittest.main()
