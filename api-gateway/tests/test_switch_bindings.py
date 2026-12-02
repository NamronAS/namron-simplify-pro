"""Direkte binding bryter -> enheter/gruppe og enhetsgrupper (switch_bindings.py), mot en falsk ZHA."""
import asyncio
import copy
import tempfile
import unittest
from pathlib import Path

from fastapi import HTTPException

import app.main as main
import app.switch_bindings as sb
from app.device_settings import build_settings
from app.state_store import GatewayStateStore
from app.zigbee_pairing import ZigbeePairingManager

SYSTEM = "system-primary"
SWITCH_IEEE = "38:39:8f:ff:fe:8f:70:f3"
DIMMER_IEEE = "b0:c7:de:ff:fe:77:d0:67"
RELAY_IEEE = "0c:ae:5f:ff:fe:bf:a3:5e"
THERMO_IEEE = "94:a0:81:ff:fe:f1:de:b0"
COORD_IEEE = "00:21:2e:ff:ff:0f:00:35"


def _ep(inn, out):
    return {"input_clusters": [f"0x{c:04x}" for c in inn], "output_clusters": [f"0x{c:04x}" for c in out]}


class FakeZha:
    """Signaturer som lest fra Pi-riggen 2026-12-02 (bryteren paret med 2 kanaler)."""

    def __init__(self) -> None:
        self.groups: dict[int, dict] = {
            0: {"group_id": 0, "name": "Lightlink Group",
                "members": [{"endpoint_id": 1, "device": {"ieee": COORD_IEEE, "device_reg_id": "coord"}}]},
        }
        self.next_id = 0x1001
        self.requests: list[str] = []
        self.confirmed = ""  # quirkens `bindings`-sensor
        self.binding_error = "ingen"
        self.auto_confirm = False
        self.reject_ieees: set[str] = set()
        self.zha_devices = [
            {"ieee": COORD_IEEE, "nwk": 0, "device_type": "Coordinator", "active_coordinator": True,
             "signature": {"endpoints": {"1": _ep([0x0000], [])}}},
            {"ieee": SWITCH_IEEE, "nwk": 0x3E1C, "device_type": "EndDevice",
             "signature": {"endpoints": {
                 "1": _ep([0x0000, 0x0001, 0x0003, 0x0020, 0xE004], [0x0003, 0x0004, 0x0005, 0x0006, 0x0008, 0x0019]),
                 "2": _ep([0x0000, 0x0003], [0x0003, 0x0006, 0x0008]),
             }}},
            {"ieee": DIMMER_IEEE, "nwk": 0x2335, "device_type": "Router",
             "signature": {"endpoints": {"1": _ep([0x0000, 0x0003, 0x0004, 0x0005, 0x0006, 0x0008], [0x0019])}}},
            {"ieee": RELAY_IEEE, "nwk": 0x163A, "device_type": "Router",
             "signature": {"endpoints": {"1": _ep([0x0000, 0x0003, 0x0004, 0x0005, 0x0006], [0x0019])}}},
            {"ieee": THERMO_IEEE, "nwk": 0xF0DA, "device_type": "Router",
             "signature": {"endpoints": {"1": _ep([0x0000, 0x0004, 0x0006, 0x0201], [0x0019])}}},
        ]

    # -- HA-kall --------------------------------------------------------------
    async def get_devices(self):
        switch_entities = [
            {"entity_id": "sensor.bryter_batteri", "entity_category": "diagnostic",
             "translation_key": None, "state": "90", "attributes": {"device_class": "battery"}},
            {"entity_id": "sensor.bryter_bindings", "entity_category": "diagnostic",
             "translation_key": "bindings", "state": self.confirmed or "ingen", "attributes": {}},
            {"entity_id": "sensor.bryter_binding_error", "entity_category": "diagnostic",
             "translation_key": "binding_error", "state": self.binding_error, "attributes": {}},
        ]
        return copy.deepcopy([
            {"id": "switch", "name": "Bryter gang", "model": "Simplify trådløs bryter",
             "device_type": "remote", "_zha_ieee": SWITCH_IEEE, "entities": switch_entities},
            {"id": "dimmer", "name": "Stue tak", "model": "Simplify Smart puck dimmer", "area_id": "stue",
             "device_type": "light", "_zha_ieee": DIMMER_IEEE,
             "entities": [{"entity_id": "light.stue", "attributes": {"supported_color_modes": ["brightness"]}}]},
            {"id": "relay", "name": "Kjøkken", "model": "Simplify Smart puck relé",
             "device_type": "switch", "_zha_ieee": RELAY_IEEE, "entities": []},
            {"id": "thermo", "name": "Bad", "model": "Simplify Termostat 16A",
             "device_type": "climate", "_zha_ieee": THERMO_IEEE, "entities": []},
        ])

    async def get_zha_devices(self):
        return copy.deepcopy(self.zha_devices)

    async def get_zha_groups(self):
        return copy.deepcopy(list(self.groups.values()))

    def _reg_id(self, ieee):
        return {SWITCH_IEEE: "switch", DIMMER_IEEE: "dimmer", RELAY_IEEE: "relay",
                THERMO_IEEE: "thermo", COORD_IEEE: "coord"}[ieee]

    async def create_zha_group(self, name, members=None):
        assert all(g["name"] != name for g in self.groups.values())
        group_id, self.next_id = self.next_id, self.next_id + 1
        self.groups[group_id] = {"group_id": group_id, "name": name, "members": []}
        if members:
            await self.add_zha_group_members(group_id, members)
        return {"group_id": group_id, "name": name}

    async def add_zha_group_members(self, group_id, members):
        for m in members:
            if m["ieee"] in self.reject_ieees:
                continue  # enheten svarte ikke SUCCESS - zigpy registrerer den ikke
            self.groups[group_id]["members"].append(
                {"endpoint_id": m["endpoint_id"], "device": {"ieee": m["ieee"], "device_reg_id": self._reg_id(m["ieee"])}}
            )
        return {}

    async def remove_zha_group_members(self, group_id, members):
        drop = {(m["ieee"], m["endpoint_id"]) for m in members}
        self.groups[group_id]["members"] = [
            m for m in self.groups[group_id]["members"] if (m["device"]["ieee"], m["endpoint_id"]) not in drop
        ]
        return {}

    async def remove_zha_groups(self, group_ids):
        for gid in group_ids:
            self.groups.pop(gid, None)

    async def set_zha_cluster_attribute(self, ieee, endpoint_id, cluster_id, attribute, value):
        assert (ieee, endpoint_id, cluster_id, attribute) == (SWITCH_IEEE, 1, 0xE004, 0xFE20)
        self.requests.append(value)
        if self.auto_confirm:
            self.confirmed = value.lstrip("!")

    def members_of(self, group_id):
        return sorted(m["device"]["device_reg_id"] for m in self.groups[group_id]["members"])


_PATCHED = (
    "get_devices", "get_zha_devices", "get_zha_groups", "create_zha_group", "add_zha_group_members",
    "remove_zha_group_members", "remove_zha_groups", "set_zha_cluster_attribute",
)


class SwitchBindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.zha = FakeZha()
        self._originals = {name: getattr(sb.ha, name) for name in _PATCHED}
        for name in _PATCHED:
            setattr(sb.ha, name, getattr(self.zha, name))
        self._tmp = tempfile.TemporaryDirectory()
        self.store = GatewayStateStore(db_path=str(Path(self._tmp.name) / "gateway.db"))

    async def asyncTearDown(self) -> None:
        for name, original in self._originals.items():
            setattr(sb.ha, name, original)
        self._tmp.cleanup()

    def _channel(self, view, channel):
        return next(c for c in view["channels"] if c["channel"] == channel)

    # -- rene hjelpere -----------------------------------------------------------
    def test_channels_follow_endpoints_with_on_off_out(self):
        self.assertEqual(sb.switch_channels(self.zha.zha_devices[1]), [1, 2])
        self.assertEqual(sb.target_endpoint(self.zha.zha_devices[2]), 1)

    def test_features(self):
        light = {"entities": [{"entity_id": "light.x", "attributes": {"supported_color_modes": ["color_temp"]}}]}
        cct = {"signature": {"endpoints": {"1": _ep([0x0004, 0x0006, 0x0008, 0x0300], [])}}}
        self.assertEqual(sb.target_features(light, cct), ["on_off", "level", "color_temp"])
        self.assertEqual(sb.target_features({}, self.zha.zha_devices[3]), ["on_off"])

    def test_parse_and_errors(self):
        self.assertEqual(sb.parse_bindings("1=0x1001;2=4098;bad"), {1: 0x1001, 2: 0x1002})
        device = {"entities": [{"translation_key": "binding_error",
                                "state": "Kanal 2: bryteren avviste bindingen (TABLE_FULL)"}]}
        self.assertEqual(sb.binding_errors(device), {2: "Kanal 2: bryteren avviste bindingen (TABLE_FULL)"})

    def test_binding_sensors_are_not_settings(self):
        entities = [{"entity_id": "sensor.b", "entity_category": "diagnostic", "translation_key": "bindings", "state": "x"}]
        self.assertEqual(build_settings(entities), [])

    # -- flyt ------------------------------------------------------------------
    async def test_new_switch_is_unbound_with_pencils(self):
        view = await sb.describe(self.store, SYSTEM, "switch")
        self.assertEqual(view["kind"], "switch")
        self.assertEqual([c["status"] for c in view["channels"]], ["unbound", "unbound"])
        self.assertFalse(view["switch_ready"])

    async def test_prebind_creates_empty_channel_groups_and_queues_binding(self):
        await sb.prebind(self.store, SYSTEM, "switch")
        rows = self.store.list_switch_channels(SYSTEM, "switch")
        self.assertEqual([r["group_id"] for r in rows], [0x1001, 0x1002])
        # Alltid tvunget («!»): en bryter som pares på nytt etter fabrikkreset har mistet
        # bindingene selv om quirken husker dem som bekreftet
        self.assertEqual(self.zha.requests, ["!1=0x1001;2=0x1002"])
        self.assertEqual(self.zha.members_of(0x1001), [])

        self.zha.confirmed = "1=0x1001;2=0x1002"
        await sb.prebind(self.store, SYSTEM, "switch")  # samme grupper, men bindes på nytt
        self.assertEqual(len(self.zha.groups), 3)
        self.assertEqual(self.zha.requests[-1], "!1=0x1001;2=0x1002")

    async def test_bind_devices_waits_for_wake_then_bound(self):
        view = await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer", "relay"])
        channel = self._channel(view, 1)
        self.assertEqual(channel["status"], "pending")  # bryteren må vekkes
        self.assertTrue(view["awaiting_wake"])
        self.assertEqual(channel["device_ids"], ["dimmer", "relay"])
        self.assertEqual(self.zha.members_of(0x1001), ["dimmer", "relay"])

        self.zha.confirmed = self.zha.requests[-1]  # quirken: bryteren våknet og bekreftet
        view = await sb.describe(self.store, SYSTEM, "switch")
        self.assertEqual(self._channel(view, 1)["status"], "bound")
        self.assertEqual(self._channel(view, 2)["status"], "unbound")
        self.assertTrue(view["switch_ready"])

    async def test_changing_devices_later_needs_no_wake(self):
        self.zha.auto_confirm = True
        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer"])
        sent = len(self.zha.requests)
        view = await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["relay"])
        self.assertEqual(len(self.zha.requests), sent)  # ingen ny bindingsforespørsel
        self.assertEqual(self._channel(view, 1)["status"], "bound")
        self.assertEqual(self.zha.members_of(0x1001), ["relay"])

    async def test_unbind_empties_group_and_keeps_switch_binding(self):
        self.zha.auto_confirm = True
        await sb.set_channel(self.store, SYSTEM, "switch", 2, device_ids=["dimmer"])
        view = await sb.set_channel(self.store, SYSTEM, "switch", 2, device_ids=[])
        self.assertEqual(self._channel(view, 2)["status"], "unbound")
        self.assertEqual(self.zha.members_of(0x1002), [])
        self.assertTrue(view["switch_ready"])

    async def test_member_that_does_not_accept_is_reported(self):
        self.zha.auto_confirm = True
        self.zha.reject_ieees = {RELAY_IEEE}
        view = await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer", "relay"])
        channel = self._channel(view, 1)
        self.assertEqual(channel["status"], "error")
        self.assertEqual(channel["failed_device_ids"], ["relay"])

    async def test_switch_rejection_is_reported(self):
        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["dimmer"])
        self.zha.binding_error = "Kanal 1: bryteren avviste bindingen (TABLE_FULL)"
        view = await sb.describe(self.store, SYSTEM, "switch")
        self.assertEqual(self._channel(view, 1)["status"], "error")
        self.assertIn("TABLE_FULL", self._channel(view, 1)["error"])

    async def test_invalid_targets_rejected(self):
        for target in (["thermo"], ["switch"]):
            with self.assertRaises(sb.BindingError) as ctx:
                await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=target)
            self.assertEqual(ctx.exception.status_code, 400)
        with self.assertRaises(sb.BindingError) as ctx:
            await sb.set_channel(self.store, SYSTEM, "switch", 3, device_ids=["dimmer"])
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_non_switch_has_no_bindings(self):
        with self.assertRaises(sb.BindingError) as ctx:
            await sb.describe(self.store, SYSTEM, "dimmer")
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_candidates(self):
        result = await sb.candidates(self.store, SYSTEM, "switch")
        self.assertEqual([d["device_id"] for d in result["devices"]], ["relay", "dimmer"])
        dimmer = next(d for d in result["devices"] if d["device_id"] == "dimmer")
        self.assertEqual(dimmer["features"], ["on_off", "level"])
        self.assertEqual(result["groups"], [])

    # -- enhetsgrupper ----------------------------------------------------------
    async def test_channel_follows_user_group(self):
        self.zha.auto_confirm = True
        group = await sb.create_group(self.store, SYSTEM, "Stue", ["dimmer"])
        self.assertEqual(group["kind"], "user")
        self.assertEqual(group["name"], "Stue")
        group_id = int(group["id"])

        view = await sb.set_channel(self.store, SYSTEM, "switch", 1, group_id=group_id)
        channel = self._channel(view, 1)
        self.assertEqual(channel["target"], {"type": "group", "group_id": str(group_id)})
        self.assertEqual(channel["status"], "bound")
        channel_group = self.store.list_switch_channels(SYSTEM, "switch")[0]["group_id"]
        self.assertEqual(self.zha.members_of(channel_group), ["dimmer"])

        sent = len(self.zha.requests)
        await sb.update_group(self.store, SYSTEM, group_id, device_ids=["dimmer", "relay"], name="Stue og kjøkken")
        self.assertEqual(self.zha.members_of(channel_group), ["dimmer", "relay"])  # speilet
        self.assertEqual(len(self.zha.requests), sent)  # bryteren trenger ikke vekkes

        groups = await sb.list_groups(self.store, SYSTEM)
        user = next(g for g in groups if g["kind"] == "user")
        self.assertEqual(user["name"], "Stue og kjøkken")
        self.assertEqual(user["used_by"], [{"device_id": "switch", "channel": 1}])
        system = [g for g in groups if g["kind"] == "system"]
        self.assertEqual([g["name"] for g in system], ["Bryter gang – kanal 1", "Bryter gang – kanal 2"])
        self.assertNotIn("0", [g["id"] for g in groups])  # Lightlink-gruppen skjules

        with self.assertRaises(sb.BindingError) as ctx:
            await sb.delete_group(self.store, SYSTEM, group_id)
        self.assertEqual(ctx.exception.status_code, 409)
        with self.assertRaises(sb.BindingError) as ctx:
            await sb.update_group(self.store, SYSTEM, int(system[0]["id"]), name="x")
        self.assertEqual(ctx.exception.status_code, 400)

        await sb.set_channel(self.store, SYSTEM, "switch", 1, device_ids=["relay"])
        await sb.delete_group(self.store, SYSTEM, group_id)
        self.assertNotIn(group_id, self.zha.groups)

    async def test_remove_switch_cleans_up_channel_groups(self):
        await sb.prebind(self.store, SYSTEM, "switch")
        await sb.remove_switch(self.store, SYSTEM, "switch")
        self.assertEqual(list(self.zha.groups), [0])
        self.assertEqual(self.store.list_switch_channels(SYSTEM), [])

    # -- ruter og paring -----------------------------------------------------------
    async def test_route_requires_exactly_one_target(self):
        original = main.state_store
        main.state_store = self.store
        try:
            account = main.accounts.AccountSummary.model_construct(id="a", role="admin", is_owner=True, permissions=[])
            for body in (main.SetSwitchBindingRequest(), main.SetSwitchBindingRequest(device_ids=["d"], group_id="1")):
                with self.assertRaises(HTTPException) as ctx:
                    await main.set_switch_binding(SYSTEM, "switch", 1, body, account)
                self.assertEqual(ctx.exception.status_code, 400)
        finally:
            main.state_store = original

    async def test_pairing_ready_hook_runs(self):
        seen: list[tuple[str, bool]] = []

        async def hook(device_id, already_known):
            seen.append((device_id, already_known))

        manager = ZigbeePairingManager(event_source=lambda d: None, closer=lambda: None)
        manager.on_device_ready = hook
        session = type("S", (), {"devices": {}, "known_device_ids": {"switch"}, "id": "s", "last_progress": 0})()
        manager._handle_event(session, {"type": "device_fully_initialized",
                                         "device_info": {"ieee": SWITCH_IEEE, "device_reg_id": "switch"}})
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        self.assertEqual(seen, [("switch", True)])  # kjent fra før = rejoin


if __name__ == "__main__":
    unittest.main()
