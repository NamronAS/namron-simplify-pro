import tempfile
import unittest
from pathlib import Path

import app.main as main
from app.state_store import GatewayStateStore
from tests.test_floors_rooms import _FakeHaRegistry

SYSTEM = "system-primary"


class RoomSetupRouteTests(unittest.IsolatedAsyncioTestCase):
    """Rom-oppsettsguiden (første oppstart): status-flagg, skip, og `PUT .../room-setup` som
    gjør HA sitt Floor-/AreaRegistry likt ønsket tilstand."""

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

    async def _apply(self, floors, rooms):
        body = main.ApplyRoomSetupRequest(
            floors=[main.RoomSetupFloor(**f) for f in floors],
            rooms=[main.RoomSetupRoom(**r) for r in rooms],
        )
        return await main.apply_room_setup(SYSTEM, body, user="admin")

    async def test_status_is_not_completed_initially_even_with_ha_default_rooms(self):
        await main.ha.create_area("Stue", None, None)

        status = await main.get_room_setup_status(SYSTEM, user="admin")

        self.assertFalse(status.completed)

    async def test_skip_marks_completed_without_changing_rooms(self):
        await main.ha.create_area("Stue", None, None)

        status = await main.skip_room_setup(SYSTEM, user="admin")

        self.assertTrue(status.completed)
        self.assertTrue((await main.get_room_setup_status(SYSTEM, user="admin")).completed)
        self.assertEqual(len(await main.ha.get_areas()), 1)

    async def test_create_room_without_floor(self):
        created = await main.create_system_room(SYSTEM, main.CreateRoomRequest(name="Stue"), user="admin")

        self.assertIsNone(created.floor_id)

    async def test_apply_creates_floors_and_rooms_in_order_with_optional_floor(self):
        result = await self._apply(
            floors=[
                {"ref": "f1", "name": "1. etasje", "icon": "mdi:home"},
                {"ref": "f2", "name": "2. etasje", "icon": "mdi:stairs-up"},
            ],
            rooms=[
                {"name": "Stue", "icon": "mdi:sofa", "floor_ref": "f1"},
                {"name": "Soverom", "icon": "mdi:bed", "floor_ref": "f2"},
                {"name": "Soverom 2", "icon": "mdi:bed", "floor_ref": "f2"},
                {"name": "Garasje", "icon": "mdi:garage"},
            ],
        )

        self.assertEqual([f.name for f in result.floors], ["1. etasje", "2. etasje"])
        self.assertEqual([r.name for r in result.rooms], ["Stue", "Soverom", "Soverom 2", "Garasje"])
        floor_by_name = {f.name: f.id for f in result.floors}
        room_by_name = {r.name: r for r in result.rooms}
        self.assertEqual(room_by_name["Stue"].floor_id, floor_by_name["1. etasje"])
        self.assertEqual(room_by_name["Soverom 2"].floor_id, floor_by_name["2. etasje"])
        self.assertIsNone(room_by_name["Garasje"].floor_id)
        self.assertTrue((await main.get_room_setup_status(SYSTEM, user="admin")).completed)

    async def test_apply_keeps_updates_and_deletes_existing(self):
        old_floor = await main.ha.create_floor("Uten etg", None, 0)
        stue = await main.ha.create_area("Stue", "mdi:sofa", old_floor["floor_id"])
        await main.ha.create_area("Kjøkken", "mdi:stove", old_floor["floor_id"])

        result = await self._apply(
            floors=[{"ref": "new", "name": "1. etasje"}],
            rooms=[
                {"id": stue["area_id"], "name": "Stue", "icon": "mdi:sofa", "floor_ref": "new"},
                {"name": "Bad", "icon": "mdi:shower"},
            ],
        )

        self.assertEqual([f.name for f in result.floors], ["1. etasje"])
        self.assertEqual([r.name for r in result.rooms], ["Stue", "Bad"])
        self.assertEqual(result.rooms[0].id, stue["area_id"])
        self.assertEqual(result.rooms[0].floor_id, result.floors[0].id)

    async def test_apply_allows_replacing_a_deleted_room_with_same_name(self):
        """Slettinger skjer før opprettelser, så et nytt rom kan gjenbruke navnet til et rom
        brukeren valgte bort (HA krever unike romnavn)."""
        await main.ha.create_area("Bad", None, None)

        result = await self._apply(floors=[], rooms=[{"name": "Bad", "icon": "mdi:shower"}])

        self.assertEqual([r.name for r in result.rooms], ["Bad"])

    async def test_apply_rejects_duplicate_room_names_before_changing_anything(self):
        await main.ha.create_area("Stue", None, None)

        with self.assertRaises(main.HTTPException) as ctx:
            await self._apply(floors=[], rooms=[{"name": "Bad"}, {"name": "bad "}])

        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual([a["name"] for a in await main.ha.get_areas()], ["Stue"])
        self.assertFalse((await main.get_room_setup_status(SYSTEM, user="admin")).completed)

    async def test_apply_rejects_unknown_floor_ref(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await self._apply(floors=[], rooms=[{"name": "Stue", "floor_ref": "missing"}])

        self.assertEqual(ctx.exception.status_code, 400)

    async def test_apply_rejects_unknown_existing_room_id(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await self._apply(floors=[], rooms=[{"id": "nope", "name": "Stue"}])

        self.assertEqual(ctx.exception.status_code, 404)


if __name__ == "__main__":
    unittest.main()
