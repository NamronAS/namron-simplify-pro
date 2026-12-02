"""Reparer og erstatt Zigbee-enheter (device_replacement.py), mot en falsk HA/ZHA."""
import copy
import tempfile
import unittest
from pathlib import Path

import app.device_replacement as dr
import app.main as main
import app.switch_bindings as sb
from app.state_store import GatewayStateStore
from app.zigbee_pairing import _Session
from test_switch_bindings import (
    DIMMER_IEEE,
    RELAY_IEEE,
    SWITCH_IEEE,
    SYSTEM,
    THERMO_IEEE,
    COORD_IEEE,
    FakeZha,
    _ep,
)

NEW_DIMMER_IEEE = "a4:c1:38:00:00:00:00:01"
NEW_SWITCH_IEEE = "38:39:8f:ff:fe:00:00:02"


class FakeHa(FakeZha):
    """FakeZha + entity-register, sletting og nye enheter som kan ta over."""

    def __init__(self) -> None:
        super().__init__()
        self.removed: set[str] = set()
        self.device_updates: dict[str, dict] = {}
        self.cluster_writes: list[tuple[str, str]] = []
        self.zha_devices += [
            {"ieee": NEW_DIMMER_IEEE, "nwk": 0x1111, "device_type": "Router",
             "signature": {"endpoints": {"1": _ep([0x0000, 0x0003, 0x0004, 0x0005, 0x0006, 0x0008], [0x0019])}}},
            {"ieee": NEW_SWITCH_IEEE, "nwk": 0x2222, "device_type": "EndDevice",
             "signature": copy.deepcopy(self.zha_devices[1]["signature"])},
        ]
        self.registry = [
            {"entity_id": "light.stue", "unique_id": f"{DIMMER_IEEE}-1", "device_id": "dimmer",
             "platform": "zha", "translation_key": None, "original_name": None, "name": "Taklys", "icon": None},
            {"entity_id": "sensor.stue_effekt", "unique_id": f"{DIMMER_IEEE}-1-2820-active_power",
             "device_id": "dimmer", "platform": "zha", "translation_key": None, "original_name": "Effekt",
             "name": None, "icon": None},
            {"entity_id": "light.ny_dimmer", "unique_id": f"{NEW_DIMMER_IEEE}-1", "device_id": "dimmer2",
             "platform": "zha", "translation_key": None, "original_name": None, "name": None, "icon": None},
            {"entity_id": "sensor.ny_dimmer_effekt", "unique_id": f"{NEW_DIMMER_IEEE}-1-2820-active_power",
             "device_id": "dimmer2", "platform": "zha", "translation_key": None, "original_name": "Effekt",
             "name": None, "icon": None},
            {"entity_id": "sensor.ny_dimmer_ekstra", "unique_id": f"{NEW_DIMMER_IEEE}-1-1794",
             "device_id": "dimmer2", "platform": "zha", "translation_key": None, "original_name": "Energi",
             "name": None, "icon": None},
        ]

    def _reg_id(self, ieee):
        return {NEW_DIMMER_IEEE: "dimmer2", NEW_SWITCH_IEEE: "switch2"}.get(ieee) or super()._reg_id(ieee)

    async def get_devices(self):
        devices = await super().get_devices()
        switch = next(d for d in devices if d["id"] == "switch")
        devices += [
            {"id": "dimmer2", "name": "Simplify Smart puck dimmer", "model": "Simplify Smart puck dimmer",
             "device_type": "light", "_zha_ieee": NEW_DIMMER_IEEE,
             "entities": [{"entity_id": "light.ny_dimmer", "attributes": {"supported_color_modes": ["brightness"]}}]},
            {**copy.deepcopy(switch), "id": "switch2", "name": "Simplify trådløs bryter",
             "_zha_ieee": NEW_SWITCH_IEEE},
        ]
        for device in devices:
            device.update(self.device_updates.get(device["id"], {}))
        return [d for d in devices if d["id"] not in self.removed]

    async def get_zha_devices(self):
        gone = {self._ieee_of(d) for d in self.removed}
        return [z for z in await super().get_zha_devices() if z["ieee"] not in gone]

    def _ieee_of(self, device_id):
        return {"dimmer": DIMMER_IEEE, "switch": SWITCH_IEEE, "relay": RELAY_IEEE, "thermo": THERMO_IEEE,
                "dimmer2": NEW_DIMMER_IEEE, "switch2": NEW_SWITCH_IEEE, "coord": COORD_IEEE}[device_id]

    async def set_zha_cluster_attribute(self, ieee, endpoint_id, cluster_id, attribute, value):
        self.cluster_writes.append((ieee, value))
        self.requests.append(value)

    async def get_entity_registry(self):
        return copy.deepcopy(self.registry)

    async def update_entity(self, entity_id, **fields):
        entry = next(e for e in self.registry if e["entity_id"] == entity_id)
        new_id = fields.pop("new_entity_id", None)
        if new_id and any(e["entity_id"] == new_id for e in self.registry):
            raise sb.ha.HACommandError("Entity ID is already registered", code="invalid_info")
        if new_id:
            entry["entity_id"] = new_id
        entry.update(fields)
        return entry

    async def update_device(self, device_id, fields):
        self.device_updates.setdefault(device_id, {}).update(fields)
        return {}

    async def remove_device(self, device_id, ieee):
        self.removed.add(device_id)
        self.registry = [e for e in self.registry if e["device_id"] != device_id]
        for group in self.groups.values():
            group["members"] = [m for m in group["members"] if m["device"]["ieee"] != ieee]


_PATCHED = (
    "get_devices", "get_zha_devices", "get_zha_groups", "create_zha_group", "add_zha_group_members",
    "remove_zha_group_members", "remove_zha_groups", "set_zha_cluster_attribute",
    "get_entity_registry", "update_entity", "update_device",
)


class DeviceReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.ha = FakeHa()
        self._originals = {name: getattr(sb.ha, name) for name in _PATCHED}
        for name in _PATCHED:
            setattr(sb.ha, name, getattr(self.ha, name))
        self._tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStateStore(db_path=str(Path(self._tmp.name) / "gateway.db"))
        self.recompiled: list[str] = []
        dr.RENAME_RETRY_SECONDS = 0

    async def asyncTearDown(self) -> None:
        for name, original in self._originals.items():
            setattr(sb.ha, name, original)
        self._tmp.cleanup()

    async def _recompile(self, system_id, automation_id):
        self.recompiled.append(automation_id)

    async def _replace(self, old, new):
        return await dr.replace(
            self.store, SYSTEM, old, new,
            remove_device=self.ha.remove_device, recompile_automation=self._recompile, replaced_by="acc",
        )

    def _automation(self, device_id):
        return self.store.create_automation(
            "auto-1", SYSTEM, name="Kveld", folder_id=None, enabled=True,
            definition={"triggers": [{"type": "device", "device_id": device_id}],
                        "actions": [{"type": "device", "device_id": device_id, "capability": "onoff"}]},
        )

    # -- rene hjelpere ----------------------------------------------------------
    def test_entities_match_on_unique_id_without_ieee(self):
        old = [e for e in self.ha.registry if e["device_id"] == "dimmer"]
        new = [e for e in self.ha.registry if e["device_id"] == "dimmer2"]
        pairs, unmatched = dr.match_entities(old, DIMMER_IEEE, new, NEW_DIMMER_IEEE)
        self.assertEqual(
            [(o["entity_id"], n["entity_id"]) for o, n in pairs],
            [("light.stue", "light.ny_dimmer"), ("sensor.stue_effekt", "sensor.ny_dimmer_effekt")],
        )
        self.assertEqual(unmatched, [])

    def test_swap_id_in_nested_definition(self):
        swapped = GatewayStateStore._swap_id({"a": ["x", "old", "new"], "b": {"device_id": "old"}}, "old", "new")
        self.assertEqual(swapped, {"a": ["x", "new"], "b": {"device_id": "new"}})

    # -- erstatt ------------------------------------------------------------------
    async def test_replace_target_takes_over_everything(self):
        # Bryterkanal 1 styrer dimmeren, og dimmeren er med i en enhetsgruppe
        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer", "relay"])
        group = await sb.create_group(self.store, SYSTEM, "Stue", ["dimmer"])
        self.store.set_device_icon(SYSTEM, "dimmer", "ceiling")
        self.store.set_home_favorites("user-1", [], ["relay", "dimmer"])
        automation = self._automation("dimmer")
        self.ha.device_updates["dimmer"] = {"name_by_user": "Stue tak", "area_id": "stue"}

        report = await self._replace("dimmer", "dimmer2")

        self.assertIn("dimmer", self.ha.removed)
        # Grupper: kanalgruppen og enhetsgruppen
        self.assertEqual(self.ha.members_of(0x1001), ["dimmer2", "relay"])
        self.assertEqual(self.ha.members_of(int(group["id"])), ["dimmer2"])
        self.assertEqual(report["groups_restored"], 2)
        view = await sb.describe(self.store, SYSTEM, "switch")
        channel = view["channels"][0]
        self.assertEqual(channel["target"]["device_ids"], ["dimmer2", "relay"])
        self.assertEqual(channel["failed_device_ids"], [])
        # Entiteter (insights/historikk følger entity_id) + brukerens navn
        by_id = {e["entity_id"]: e for e in self.ha.registry}
        self.assertEqual(by_id["light.stue"]["device_id"], "dimmer2")
        self.assertEqual(by_id["light.stue"]["name"], "Taklys")
        self.assertEqual(by_id["sensor.stue_effekt"]["device_id"], "dimmer2")
        self.assertIn("sensor.ny_dimmer_ekstra", by_id)  # ny entitet uten motpart beholdes
        self.assertEqual(report["entities_moved"], 2)
        # Navn/rom, ikon, favoritter, automasjoner
        self.assertEqual(self.ha.device_updates["dimmer2"], {"name_by_user": "Stue tak", "area_id": "stue"})
        self.assertEqual(self.store.list_device_icons(SYSTEM), {"dimmer2": "ceiling"})
        self.assertEqual(self.store.get_home_favorites("user-1")["device_ids_ordered"], ["relay", "dimmer2"])
        definition = self.store.get_automation(SYSTEM, automation["id"])["definition"]
        self.assertEqual(definition["triggers"][0]["device_id"], "dimmer2")
        self.assertEqual(definition["actions"][0]["device_id"], "dimmer2")
        self.assertEqual(self.recompiled, [automation["id"]])
        # Sporbarhet
        self.assertEqual(self.store.resolve_replaced_device_id(SYSTEM, "dimmer"), "dimmer2")
        self.assertIsNone(self.store.resolve_replaced_device_id(SYSTEM, "dimmer2"))

    async def test_replace_switch_keeps_channel_groups_and_rebinds_new_switch(self):
        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer"])
        await sb.prebind(self.store, SYSTEM, "switch2")  # nyparet bryter fikk egne, tomme grupper
        self.assertEqual(len(self.store.list_switch_channels(SYSTEM, "switch2")), 2)

        report = await self._replace("switch", "switch2")

        rows = self.store.list_switch_channels(SYSTEM, "switch2")
        self.assertEqual([r["group_id"] for r in rows], [0x1001, 0x1002])
        self.assertEqual(rows[0]["device_ids"], ["dimmer"])
        self.assertEqual(self.store.list_switch_channels(SYSTEM, "switch"), [])
        self.assertEqual(sorted(self.ha.groups), [0, 0x1001, 0x1002])  # den nyes tomme grupper er borte
        self.assertEqual(self.ha.cluster_writes[-1], (NEW_SWITCH_IEEE, "!1=0x1001;2=0x1002"))
        self.assertEqual(self.ha.members_of(0x1001), ["dimmer"])  # målet uendret
        self.assertEqual(report["switch_channels_moved"], 2)

    async def test_incompatible_device_is_rejected_before_anything_changes(self):
        with self.assertRaises(dr.ReplacementError) as ctx:
            await self._replace("dimmer", "switch2")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(self.ha.removed, set())
        with self.assertRaises(dr.ReplacementError):
            await self._replace("dimmer", "dimmer")

    async def test_switch_with_fewer_channels_is_rejected(self):
        await sb.set_channel(self.store, SYSTEM, "switch", 2, device_ids=["dimmer"])
        self.ha.zha_devices[-1]["signature"]["endpoints"].pop("2")
        with self.assertRaises(dr.ReplacementError) as ctx:
            await self._replace("switch", "switch2")
        self.assertIn("missing: 2", ctx.exception.detail)
        self.assertEqual(self.ha.removed, set())

    # -- reparer ------------------------------------------------------------------
    async def test_repair_readds_groups_and_forces_switch_rebind(self):
        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer"])
        report = await dr.repair(self.store, SYSTEM, "dimmer")
        self.assertEqual(report["groups_restored"], 1)
        self.assertEqual(self.ha.members_of(0x1001), ["dimmer"])

        self.ha.requests.clear()
        report = await dr.repair(self.store, SYSTEM, "switch")
        self.assertTrue(report["bindings_requeued"])
        self.assertEqual(self.ha.requests, ["!1=0x1001;2=0x1002"])

    # -- paringskroken -------------------------------------------------------------
    async def test_pairing_hook_dispatches_by_purpose(self):
        original_store, original_remove = main.state_store, main._remove_zha_device
        main.state_store = self.store
        main._remove_zha_device = self.ha.remove_device
        manager = main.pairing_manager
        try:
            # Reparer, men en annen (ny) enhet dukker opp -> appen kan tilby erstatt
            manager._session = _Session(60, "acc", set())
            manager._session.purpose = {"type": "repair", "device_id": "dimmer", "status": "waiting"}
            await main._on_paired_device_ready(SYSTEM, "dimmer2", False)
            self.assertEqual(manager.purpose["status"], "different_device")
            self.assertEqual(manager.purpose["new_device_id"], "dimmer2")

            # Erstatt: første nye enhet tar plassen
            manager._session = _Session(60, "acc", set())
            manager._session.purpose = {"type": "replace", "device_id": "dimmer", "status": "waiting",
                                        "started_by": "acc"}
            await main._on_paired_device_ready(SYSTEM, "dimmer2", False)
            self.assertEqual(manager.purpose["status"], "done", manager.purpose)
            self.assertEqual(manager.purpose["result"], "replace")
            self.assertIn("dimmer", self.ha.removed)
        finally:
            main.state_store, main._remove_zha_device = original_store, original_remove
            manager._session = None


if __name__ == "__main__":
    unittest.main()
