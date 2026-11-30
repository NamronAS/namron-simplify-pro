import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import app.main as main
from app.state_store import GatewayStateStore


class AutomationRouteTests(unittest.IsolatedAsyncioTestCase):
    """Automations/automation-folders are a pure gateway-owned CRUD surface today (no HA
    coupling yet - see docs/api/automation-model.md for the planned `definition` compiler).
    Covers the CRUD gaps closed 2026-09-01: DELETE automation, PATCH/DELETE automation-folder."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        self._tmp_dir.cleanup()

    async def test_create_and_delete_automation(self):
        created = await main.create_automation(
            "system-primary", main.AutomationCreateRequest(name="Party"), user="admin"
        )
        self.assertTrue(created.enabled)

        remaining = await main.delete_automation("system-primary", created.id, user="admin")
        self.assertEqual(remaining, [])

    async def test_delete_unknown_automation_returns_404(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_automation("system-primary", "does-not-exist", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_patch_automation_folder_renames(self):
        folder = await main.create_automation_folder(
            "system-primary", main.AutomationFolderCreateRequest(name="1st"), user="admin"
        )

        updated = await main.patch_automation_folder(
            "system-primary",
            folder.id,
            main.AutomationFolderPatchRequest(name="Ferie"),
            user="admin",
        )

        self.assertEqual(updated.name, "Ferie")

    async def test_delete_automation_folder_blocked_while_it_has_automations(self):
        folder = await main.create_automation_folder(
            "system-primary", main.AutomationFolderCreateRequest(name="1st"), user="admin"
        )
        await main.create_automation(
            "system-primary",
            main.AutomationCreateRequest(name="Open light", folder_id=folder.id),
            user="admin",
        )

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_automation_folder("system-primary", folder.id, user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_delete_automation_folder_succeeds_once_empty(self):
        folder = await main.create_automation_folder(
            "system-primary", main.AutomationFolderCreateRequest(name="1st"), user="admin"
        )

        remaining = await main.delete_automation_folder("system-primary", folder.id, user="admin")

        self.assertEqual(remaining, [])


class AutomationCompileIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Covers main.py's `_compile_and_sync_automation` wiring - the actual compile/Jinja logic
    is covered thoroughly in test_automation_compiler.py; this only checks main.py calls the
    right ha_client functions with the right arguments and stores the result correctly."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))

        self._original_get_devices = main.ha.get_devices
        self._original_get_weather_entity_id = main.ha.get_weather_entity_id
        self._original_write_automation = main.ha.write_automation
        self._original_set_automation_enabled = main.ha.set_automation_enabled
        self._original_delete_automation_config = main.ha.delete_automation_config
        self._original_resolve_automation_entity_ids = main.ha.resolve_automation_entity_ids

        light_device = {
            "id": "dev_light",
            "entities": [{"entity_id": "light.stue", "state": "on", "attributes": {"brightness": 128}}],
        }
        main.ha.get_devices = AsyncMock(return_value=[light_device])
        main.ha.get_weather_entity_id = AsyncMock(return_value=None)
        main.ha.write_automation = AsyncMock(return_value={})
        main.ha.set_automation_enabled = AsyncMock(return_value={})
        main.ha.delete_automation_config = AsyncMock(return_value=None)
        # Cross-automation actions (action.type: automation) aren't exercised by these tests -
        # see test_automation_compiler.py for that logic - so an empty map is enough here.
        main.ha.resolve_automation_entity_ids = AsyncMock(return_value={})

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        main.ha.get_devices = self._original_get_devices
        main.ha.get_weather_entity_id = self._original_get_weather_entity_id
        main.ha.resolve_automation_entity_ids = self._original_resolve_automation_entity_ids
        main.ha.write_automation = self._original_write_automation
        main.ha.set_automation_enabled = self._original_set_automation_enabled
        main.ha.delete_automation_config = self._original_delete_automation_config
        self._tmp_dir.cleanup()

    async def test_create_with_empty_definition_never_touches_ha(self):
        await main.create_automation(
            "system-primary", main.AutomationCreateRequest(name="Party"), user="admin"
        )

        main.ha.get_devices.assert_not_called()
        main.ha.write_automation.assert_not_called()

    async def test_create_with_valid_definition_compiles_and_writes_to_ha(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [
                {"type": "device", "device_id": "dev_light", "capability_id": "onoff", "value": True}
            ],
        }
        created = await main.create_automation(
            "system-primary",
            main.AutomationCreateRequest(name="Party", definition=definition),
            user="admin",
        )

        self.assertIsNone(created.compile_error)
        self.assertEqual(created.ha_automation_id, f"namron_{created.id}")
        main.ha.write_automation.assert_awaited_once()
        ha_id_arg, config_arg = main.ha.write_automation.call_args.args
        self.assertEqual(ha_id_arg, created.ha_automation_id)
        self.assertEqual(config_arg["alias"], "Party")
        main.ha.set_automation_enabled.assert_awaited_once_with(created.ha_automation_id, True)

    async def test_create_with_dangling_device_reference_saves_with_compile_error(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [
                {"type": "device", "device_id": "dev_missing", "capability_id": "onoff", "value": True}
            ],
        }
        created = await main.create_automation(
            "system-primary",
            main.AutomationCreateRequest(name="Broken", definition=definition),
            user="admin",
        )

        self.assertIsNone(created.ha_automation_id)
        self.assertIsNotNone(created.compile_error)
        main.ha.write_automation.assert_not_called()

    async def test_patch_definition_recompiles(self):
        created = await main.create_automation(
            "system-primary", main.AutomationCreateRequest(name="Party"), user="admin"
        )
        main.ha.write_automation.assert_not_called()

        definition = {
            "trigger": {"type": "manual"},
            "action_true": [{"type": "mode", "mode_id": "mode_home"}],
        }
        updated = await main.patch_automation(
            "system-primary", created.id, main.AutomationPatchRequest(definition=definition), user="admin"
        )

        self.assertEqual(updated.ha_automation_id, f"namron_{created.id}")
        main.ha.write_automation.assert_awaited_once()

    async def test_delete_removes_compiled_ha_automation(self):
        definition = {
            "trigger": {"type": "manual"},
            "action_true": [{"type": "mode", "mode_id": "mode_home"}],
        }
        created = await main.create_automation(
            "system-primary",
            main.AutomationCreateRequest(name="Party", definition=definition),
            user="admin",
        )

        await main.delete_automation("system-primary", created.id, user="admin")

        main.ha.delete_automation_config.assert_awaited_once_with(created.ha_automation_id)

    async def test_delete_without_ha_automation_skips_ha_call(self):
        created = await main.create_automation(
            "system-primary", main.AutomationCreateRequest(name="Party"), user="admin"
        )

        await main.delete_automation("system-primary", created.id, user="admin")

        main.ha.delete_automation_config.assert_not_called()


if __name__ == "__main__":
    unittest.main()
