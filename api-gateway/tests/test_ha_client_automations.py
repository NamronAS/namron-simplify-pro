"""
Covers the bug found live 2026-09-01: `ha_automation_id` (our own config-key/unique_id) is NOT
the HA entity_id automation services must be called with - HA derives the entity_id by
slugifying `alias` instead (e.g. alias "Test" -> `automation.test`). `set_automation_enabled`/
`trigger_automation` originally called services with `entity_id: ha_automation_id` directly,
which HA rejected with 400 Bad Request. See ha_client.py's module comment above
`write_automation` for the full story.
"""
import unittest
from unittest.mock import AsyncMock

import app.ha_client as ha_client


class ResolveAutomationEntityIdTests(unittest.IsolatedAsyncioTestCase):
    _ENTITY_REGISTRY = [
        {"platform": "automation", "unique_id": "namron_aut_1", "entity_id": "automation.test"},
        {"platform": "automation", "unique_id": "namron_aut_2", "entity_id": "automation.party"},
        {"platform": "light", "unique_id": "namron_aut_1", "entity_id": "light.decoy"},
    ]

    async def asyncSetUp(self) -> None:
        self._original_ws_query = ha_client._ws_query
        ha_client._ws_query = AsyncMock(return_value=self._ENTITY_REGISTRY)

    async def asyncTearDown(self) -> None:
        ha_client._ws_query = self._original_ws_query

    async def test_resolves_entity_id_by_unique_id_not_by_domain_guess(self):
        entity_id = await ha_client._resolve_automation_entity_id("namron_aut_1")

        self.assertEqual(entity_id, "automation.test")

    async def test_ignores_matching_unique_id_on_a_different_platform(self):
        # A light entity happens to share the same unique_id string in the fixture above -
        # must not be picked just because the id matches, only platform == "automation" counts.
        entity_id = await ha_client._resolve_automation_entity_id("namron_aut_1")

        self.assertNotEqual(entity_id, "light.decoy")

    async def test_returns_none_for_an_automation_not_registered_yet(self):
        entity_id = await ha_client._resolve_automation_entity_id("namron_aut_unknown")

        self.assertIsNone(entity_id)

    async def test_batch_resolve_returns_only_the_requested_ids_that_matched(self):
        result = await ha_client.resolve_automation_entity_ids(["namron_aut_1", "namron_aut_2", "namron_aut_missing"])

        self.assertEqual(result, {"namron_aut_1": "automation.test", "namron_aut_2": "automation.party"})

    async def test_batch_resolve_skips_the_ws_call_entirely_for_an_empty_list(self):
        ha_client._ws_query.reset_mock()

        result = await ha_client.resolve_automation_entity_ids([])

        self.assertEqual(result, {})
        ha_client._ws_query.assert_not_awaited()


class SetAutomationEnabledAndTriggerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._original_ws_query = ha_client._ws_query
        self._original_call_service = ha_client.call_service
        ha_client._ws_query = AsyncMock(
            return_value=[{"platform": "automation", "unique_id": "namron_aut_1", "entity_id": "automation.test"}]
        )
        ha_client.call_service = AsyncMock(return_value={})

    async def asyncTearDown(self) -> None:
        ha_client._ws_query = self._original_ws_query
        ha_client.call_service = self._original_call_service

    async def test_set_automation_enabled_calls_service_with_resolved_entity_id(self):
        await ha_client.set_automation_enabled("namron_aut_1", True)

        ha_client.call_service.assert_awaited_once_with(
            "automation", "turn_on", {"entity_id": "automation.test"}
        )

    async def test_set_automation_disabled_uses_turn_off(self):
        await ha_client.set_automation_enabled("namron_aut_1", False)

        ha_client.call_service.assert_awaited_once_with(
            "automation", "turn_off", {"entity_id": "automation.test"}
        )

    async def test_trigger_automation_calls_service_with_resolved_entity_id(self):
        await ha_client.trigger_automation("namron_aut_1")

        ha_client.call_service.assert_awaited_once_with(
            "automation", "trigger", {"entity_id": "automation.test"}
        )

    async def test_set_automation_enabled_raises_when_not_registered_in_ha_yet(self):
        with self.assertRaises(ha_client.HACommandError):
            await ha_client.set_automation_enabled("namron_aut_unknown", True)
        ha_client.call_service.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
