"""Regresjon: Namron-termostat 4512795/4512796 vist som on/off-bryter i appen.

ZHA-quirken gir termostaten mange `switch.*`-entiteter med `entity_category: config`
(skjermelementer, frostvakt, ukeprogram ...). Disse skal ikke styre enhetstype,
capabilities eller hvilken entitet `onoff` treffer.
"""

import unittest

from app.capabilities import CapabilityError, resolve_capability_command
from app.ha_client import build_device_payloads

DEVICE_ID = "dev-tstat"


def _thermostat_fixture():
    device_registry = [
        {"id": DEVICE_ID, "name": "Namron AS 4512795", "manufacturer": "Namron AS", "model": "4512795", "config_entries": ["zha"]},
    ]
    entities = [
        ("climate.namron_as_4512795_termostat", None, "heat",
         {"temperature": 22.0, "current_temperature": 21.5, "hvac_modes": ["off", "heat"], "min_temp": 5, "max_temp": 40}),
        ("sensor.namron_as_4512795_effekt", None, "0.0", {"device_class": "power"}),
        ("button.namron_as_4512795_identifiser", "diagnostic", "unknown", {}),
        ("switch.bad_namron_as_4512795_schedule", "config", "off", {}),
        ("switch.bad_namron_as_4512795_frostbeskyttelse", "config", "on", {}),
        ("switch.bad_namron_as_4512795_active_display_time", "config", "on", {}),
        ("select.bad_namron_as_4512795_arbeidsmodus", "config", "Hjem", {}),
    ]
    entity_registry = [
        {"entity_id": eid, "device_id": DEVICE_ID, "platform": "zha", "entity_category": cat, "original_name": eid}
        for eid, cat, _, _ in entities
    ]
    states = [{"entity_id": eid, "state": st, "attributes": attrs} for eid, _, st, attrs in entities]
    return device_registry, entity_registry, states


class ThermostatConfigEntityTests(unittest.TestCase):
    def setUp(self):
        (self.device,) = build_device_payloads(*_thermostat_fixture())

    def test_classified_as_thermostat_not_switch(self):
        self.assertEqual(self.device["device_type"], "climate")
        self.assertEqual(self.device["class"], "thermostat")
        self.assertEqual(self.device["state"], "heat")

    def test_capabilities_come_from_climate_not_config_switches(self):
        caps = self.device["capabilities"]
        self.assertIn("target_temperature", caps)
        self.assertIn("thermostat_mode", caps)
        self.assertIn("measure_power", caps)
        self.assertNotIn("onoff", caps)

    def test_onoff_never_hits_a_config_switch(self):
        with self.assertRaises(CapabilityError):
            resolve_capability_command(self.device["entities"], "onoff", False)

    def test_device_with_only_config_entities_falls_back(self):
        entities = [{"entity_id": "switch.x", "entity_category": "config", "state": "on", "attributes": {}}]
        cmd = resolve_capability_command(entities, "onoff", False)
        self.assertEqual(cmd["service_data"]["entity_id"], "switch.x")


if __name__ == "__main__":
    unittest.main()


def test_thermostat_action_from_hvac_action():
    from app.capabilities import build_capabilities, resolve_capability_watch

    climate = {
        "entity_id": "climate.termostat",
        "state": "heat",
        "attributes": {"temperature": 21, "current_temperature": 19, "hvac_modes": ["off", "heat"],
                       "hvac_action": "heating"},
    }
    capabilities, caps = build_capabilities([climate])
    assert "thermostat_action" in capabilities
    assert caps["thermostat_action"]["value"] == "heating"
    assert caps["thermostat_action"]["setable"] is False

    climate["attributes"]["hvac_action"] = "preheating"
    assert build_capabilities([climate])[1]["thermostat_action"]["value"] == "idle"

    del climate["attributes"]["hvac_action"]
    assert "thermostat_action" not in build_capabilities([climate])[0]

    watch = resolve_capability_watch([{**climate, "attributes": {"hvac_action": "idle"}}], "thermostat_action")
    assert "hvac_action" in watch.value_template
