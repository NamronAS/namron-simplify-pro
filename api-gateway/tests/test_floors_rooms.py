import tempfile
import unittest
from pathlib import Path
from typing import Any

import app.main as main
from app.state_store import GatewayStateStore


class _FakeHaRegistry:
    """In-memory stand-in for HA's FloorRegistry/AreaRegistry, mirroring the exact behavior
    verified live against a running HA instance 2026-08-21 (see ha_client.py docstrings):
    `create` generates the id from the name, `update` merges fields (including explicit
    `None` to clear a field), and neither registry validates `floor_id` referential
    integrity on its own - main.py's own checks are what's under test here, not HA's."""

    def __init__(self) -> None:
        self._floors: dict[str, dict[str, Any]] = {}
        self._areas: dict[str, dict[str, Any]] = {}
        self._counter = 0

    def _new_id(self, name: str) -> str:
        self._counter += 1
        return f"{name.lower().replace(' ', '_')}_{self._counter}"

    async def get_floors(self) -> list[dict[str, Any]]:
        return list(self._floors.values())

    async def create_floor(self, name: str, icon: str | None, level: int) -> dict[str, Any]:
        floor_id = self._new_id(name)
        floor = {"floor_id": floor_id, "name": name, "icon": icon, "level": level}
        self._floors[floor_id] = floor
        return floor

    async def update_floor(self, floor_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        floor = self._floors[floor_id]
        floor.update(fields)
        return floor

    async def delete_floor(self, floor_id: str) -> None:
        del self._floors[floor_id]

    async def get_areas(self) -> list[dict[str, Any]]:
        return list(self._areas.values())

    async def create_area(self, name: str, icon: str | None, floor_id: str | None) -> dict[str, Any]:
        area_id = self._new_id(name)
        area = {"area_id": area_id, "name": name, "icon": icon, "floor_id": floor_id}
        self._areas[area_id] = area
        return area

    async def update_area(self, area_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        area = self._areas[area_id]
        area.update(fields)
        return area

    async def delete_area(self, area_id: str) -> None:
        del self._areas[area_id]


class SystemFloorsRoomsRouteTests(unittest.IsolatedAsyncioTestCase):
    """Dekker etasje-/rom-ruter i main.py: HA sitt eget Floor-/AreaRegistry er sannhetskilde
    for navn/ikon/floor-tilhørighet, gatewayen legger kun til en tynn rekkefølge-overlay for
    rom (`system_room_order`) og gjenbruker HA sitt `level`-felt for etasje-rekkefølge. Se
    docs/api/app_api.md#floors-and-rooms."""

    async def asyncSetUp(self) -> None:
        self._tmp_dir = tempfile.TemporaryDirectory()
        self._original_state_store = main.state_store
        self._original_ha = main.ha
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp_dir.name) / "gateway.db"))
        main.ha = _FakeHaRegistry()

    async def asyncTearDown(self) -> None:
        main.state_store = self._original_state_store
        main.ha = self._original_ha
        self._tmp_dir.cleanup()

    async def test_get_floors_starts_empty(self):
        floors = await main.get_system_floors("system-primary", user="admin")
        self.assertEqual(floors, [])

    async def test_create_floor_appends_and_returns_it(self):
        created = await main.create_system_floor(
            "system-primary", main.CreateFloorRequest(name="1. etasje", icon="mdi:home"), user="admin"
        )

        self.assertEqual(created.name, "1. etasje")
        self.assertEqual(created.icon, "mdi:home")

        floors = await main.get_system_floors("system-primary", user="admin")
        self.assertEqual([f.id for f in floors], [created.id])

    async def test_create_floor_rejects_empty_name(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.create_system_floor("system-primary", main.CreateFloorRequest(name="   "), user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_create_floor_assigns_next_level_for_ordering(self):
        first = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="Kjeller"), user="admin")
        second = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")

        floors = await main.get_system_floors("system-primary", user="admin")
        self.assertEqual([f.id for f in floors], [first.id, second.id])

    async def test_patch_floor_renames_and_changes_icon(self):
        created = await main.create_system_floor(
            "system-primary", main.CreateFloorRequest(name="Kjeller"), user="admin"
        )

        updated = await main.patch_system_floor(
            "system-primary", created.id, main.PatchFloorRequest(name="Underetasje", icon="mdi:stairs-down"), user="admin"
        )

        self.assertEqual(updated.name, "Underetasje")
        self.assertEqual(updated.icon, "mdi:stairs-down")

    async def test_patch_floor_returns_404_for_unknown_id(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_floor(
                "system-primary", "missing", main.PatchFloorRequest(name="X"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_floor_with_rooms_is_rejected(self):
        """HA itself does NOT block this (it silently orphans the rooms) - main.py's own
        check is what's under test."""
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        await main.create_system_room(
            "system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin"
        )

        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_floor("system-primary", floor.id, user="admin")

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_delete_empty_floor_succeeds(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")

        remaining = await main.delete_system_floor("system-primary", floor.id, user="admin")

        self.assertEqual(remaining, [])

    async def test_delete_floor_returns_404_for_unknown_id(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_floor("system-primary", "missing", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_reorder_floors_applies_new_order_via_level(self):
        first = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="Kjeller"), user="admin")
        second = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")

        reordered = await main.reorder_system_floors(
            "system-primary",
            main.ReorderFloorsRequest(floor_ids_ordered=[second.id, first.id]),
            user="admin",
        )

        self.assertEqual([f.id for f in reordered], [second.id, first.id])
        # persists via HA's own `level` field, not a gateway-owned order table
        floors = {f["floor_id"]: f for f in await main.ha.get_floors()}
        self.assertLess(floors[second.id]["level"], floors[first.id]["level"])

    async def test_reorder_floors_rejects_mismatched_id_set(self):
        await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")

        with self.assertRaises(main.HTTPException) as ctx:
            await main.reorder_system_floors(
                "system-primary", main.ReorderFloorsRequest(floor_ids_ordered=["unknown"]), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_create_room_requires_existing_floor(self):
        """HA itself does NOT validate this (a dangling floor_id is accepted) - main.py's own
        check is what's under test."""
        with self.assertRaises(main.HTTPException) as ctx:
            await main.create_system_room(
                "system-primary", main.CreateRoomRequest(name="Stue", floor_id="missing"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_create_room_persists_under_floor(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")

        created = await main.create_system_room(
            "system-primary", main.CreateRoomRequest(name="Stue", icon="mdi:sofa", floor_id=floor.id), user="admin"
        )

        self.assertEqual(created.name, "Stue")
        self.assertEqual(created.icon, "mdi:sofa")
        self.assertEqual(created.floor_id, floor.id)

    async def test_get_rooms_falls_back_to_floor_level_and_name_before_any_manual_reorder(self):
        first_floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="Kjeller"), user="admin")
        second_floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        await main.create_system_room("system-primary", main.CreateRoomRequest(name="Bod", floor_id=first_floor.id), user="admin")
        stue = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=second_floor.id), user="admin")

        rooms = await main.get_system_rooms("system-primary", user="admin")

        # 1. etasje (higher level) still sorts after Kjeller by default, even though the room
        # under it was created second and would otherwise be last in insertion order.
        self.assertEqual(rooms[-1].id, stue.id)

    async def test_patch_room_moves_it_to_another_floor(self):
        first_floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="Kjeller"), user="admin")
        second_floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        room = await main.create_system_room(
            "system-primary", main.CreateRoomRequest(name="Bod", floor_id=first_floor.id), user="admin"
        )

        updated = await main.patch_system_room(
            "system-primary", room.id, main.PatchRoomRequest(floor_id=second_floor.id), user="admin"
        )

        self.assertEqual(updated.floor_id, second_floor.id)

    async def test_patch_room_rejects_unknown_floor(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        room = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin")

        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_room(
                "system-primary", room.id, main.PatchRoomRequest(floor_id="missing"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_patch_room_returns_404_for_unknown_id(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.patch_system_room(
                "system-primary", "missing", main.PatchRoomRequest(name="X"), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_room_succeeds_and_unblocks_floor_delete(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        room = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin")

        remaining = await main.delete_system_room("system-primary", room.id, user="admin")
        self.assertEqual(remaining, [])

        remaining_floors = await main.delete_system_floor("system-primary", floor.id, user="admin")
        self.assertEqual(remaining_floors, [])

    async def test_delete_room_returns_404_for_unknown_id(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.delete_system_room("system-primary", "missing", user="admin")

        self.assertEqual(ctx.exception.status_code, 404)

    async def test_reorder_rooms_applies_new_order(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        first = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin")
        second = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Kjøkken", floor_id=floor.id), user="admin")

        reordered = await main.reorder_system_rooms(
            "system-primary",
            main.ReorderRoomsRequest(room_ids_ordered=[second.id, first.id]),
            user="admin",
        )

        self.assertEqual([r.id for r in reordered], [second.id, first.id])

        # persists and is reflected on a fresh GET too, not just the mutation's own response
        rooms_again = await main.get_system_rooms("system-primary", user="admin")
        self.assertEqual([r.id for r in rooms_again], [second.id, first.id])

    async def test_reorder_rooms_rejects_mismatched_id_set(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin")

        with self.assertRaises(main.HTTPException) as ctx:
            await main.reorder_system_rooms(
                "system-primary", main.ReorderRoomsRequest(room_ids_ordered=["unknown"]), user="admin"
            )

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_new_room_appends_after_an_existing_manual_reorder(self):
        floor = await main.create_system_floor("system-primary", main.CreateFloorRequest(name="1. etasje"), user="admin")
        first = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Stue", floor_id=floor.id), user="admin")
        second = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Kjøkken", floor_id=floor.id), user="admin")
        await main.reorder_system_rooms(
            "system-primary", main.ReorderRoomsRequest(room_ids_ordered=[second.id, first.id]), user="admin"
        )

        third = await main.create_system_room("system-primary", main.CreateRoomRequest(name="Bad", floor_id=floor.id), user="admin")

        rooms = await main.get_system_rooms("system-primary", user="admin")
        self.assertEqual([r.id for r in rooms], [second.id, first.id, third.id])


if __name__ == "__main__":
    unittest.main()
