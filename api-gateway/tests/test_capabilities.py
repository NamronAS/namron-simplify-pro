import unittest

from app.capabilities import (
    CapabilityError,
    build_capabilities,
    infer_device_class,
    resolve_capability_command,
)
from app.ha_client import build_device_payloads


def _entity(entity_id, state, attributes=None, device_class=None):
    return {
        "entity_id": entity_id,
        "state": state,
        "attributes": attributes or {},
        "device_class": device_class,
    }


class InferDeviceClassTests(unittest.TestCase):
    def test_maps_known_ha_domains_to_namron_classes(self):
        self.assertEqual(infer_device_class("light"), "light")
        self.assertEqual(infer_device_class("switch"), "socket")
        self.assertEqual(infer_device_class("climate"), "thermostat")
        self.assertEqual(infer_device_class("cover"), "windowcoverings")
        self.assertEqual(infer_device_class("sensor"), "sensor")
        self.assertEqual(infer_device_class("binary_sensor"), "alarm_sensor")
        self.assertEqual(infer_device_class("lock"), "lock")
        self.assertEqual(infer_device_class("fan"), "fan")

    def test_falls_back_to_other_for_unknown_domain(self):
        self.assertEqual(infer_device_class("device"), "other")
        self.assertEqual(infer_device_class("something_new"), "other")


class DimmerCapabilityTests(unittest.TestCase):
    """Mirrors scripts/mock_mqtt_devices.py::add_dimmer - light + power/energy sensors."""

    def test_dimmer_exposes_onoff_dim_and_power_capabilities(self):
        entities = [
            _entity("light.mock_dimmer_01", "on", {"brightness": 191, "supported_color_modes": ["brightness"]}),
            _entity("sensor.mock_dimmer_01_power_w", "42.5", {"device_class": "power", "unit_of_measurement": "W"}),
            _entity("sensor.mock_dimmer_01_energy_kwh", "1.2", {"device_class": "energy", "unit_of_measurement": "kWh"}),
        ]

        capability_ids, obj = build_capabilities(entities)

        self.assertIn("onoff", capability_ids)
        self.assertIn("dim", capability_ids)
        self.assertIn("measure_power", capability_ids)
        self.assertIn("meter_power", capability_ids)
        self.assertNotIn("light_temperature", capability_ids)
        self.assertNotIn("light_hue", capability_ids)

        self.assertEqual(obj["onoff"]["value"], True)
        self.assertTrue(obj["onoff"]["setable"])
        self.assertEqual(obj["dim"]["value"], round(191 / 255, 2))
        self.assertTrue(obj["dim"]["setable"])
        self.assertEqual(obj["measure_power"]["value"], 42.5)
        self.assertFalse(obj["measure_power"]["setable"])
        self.assertEqual(obj["measure_power"]["unit"], "W")
        self.assertEqual(obj["meter_power"]["value"], 1.2)

    def test_dim_write_converts_0_to_1_scale_to_ha_brightness_255(self):
        entities = [_entity("light.mock_dimmer_01", "on", {"brightness": 100})]
        command = resolve_capability_command(entities, "dim", 0.5)
        self.assertEqual(command["domain"], "light")
        self.assertEqual(command["service"], "turn_on")
        self.assertEqual(command["service_data"], {"entity_id": "light.mock_dimmer_01", "brightness": 128})

    def test_onoff_write_picks_turn_off_for_falsy_value(self):
        entities = [_entity("light.mock_dimmer_01", "on", {})]
        command = resolve_capability_command(entities, "onoff", False)
        self.assertEqual(command["service"], "turn_off")
        self.assertEqual(command["service_data"], {"entity_id": "light.mock_dimmer_01"})


class RelayCapabilityTests(unittest.TestCase):
    """Mirrors scripts/mock_mqtt_devices.py::add_relay - switch + power/energy sensors."""

    def test_relay_exposes_only_onoff_and_power_capabilities(self):
        entities = [
            _entity("switch.mock_relay_01", "off", {}),
            _entity("sensor.mock_relay_01_power_w", "0", {"device_class": "power", "unit_of_measurement": "W"}),
        ]

        capability_ids, obj = build_capabilities(entities)

        self.assertEqual(set(capability_ids), {"onoff", "measure_power"})
        self.assertEqual(obj["onoff"]["value"], False)
        self.assertEqual(infer_device_class("switch"), "socket")

    def test_onoff_write_targets_switch_domain_when_no_light_present(self):
        entities = [_entity("switch.mock_relay_01", "off", {})]
        command = resolve_capability_command(entities, "onoff", True)
        self.assertEqual(command["domain"], "switch")
        self.assertEqual(command["service"], "turn_on")


class ThermostatCapabilityTests(unittest.TestCase):
    """Mirrors scripts/mock_mqtt_devices.py::add_thermostat."""

    def test_thermostat_exposes_target_and_measured_temperature_plus_mode(self):
        entities = [
            _entity(
                "climate.mock_thermostat_01",
                "heat",
                {
                    "current_temperature": 21.0,
                    "temperature": 21.5,
                    "min_temp": 5,
                    "max_temp": 30,
                    "target_temp_step": 0.5,
                    "hvac_modes": ["heat", "off"],
                },
            ),
        ]

        capability_ids, obj = build_capabilities(entities)

        self.assertIn("target_temperature", capability_ids)
        self.assertIn("measure_temperature", capability_ids)
        self.assertIn("thermostat_mode", capability_ids)
        self.assertEqual(obj["target_temperature"]["value"], 21.5)
        self.assertEqual(obj["target_temperature"]["min"], 5)
        self.assertEqual(obj["target_temperature"]["max"], 30)
        self.assertEqual(obj["measure_temperature"]["value"], 21.0)
        self.assertEqual(obj["thermostat_mode"]["value"], "heat")
        self.assertEqual(
            {opt["id"] for opt in obj["thermostat_mode"]["options"]}, {"heat", "off"}
        )

    def test_target_temperature_write_calls_climate_set_temperature(self):
        entities = [_entity("climate.mock_thermostat_01", "heat", {})]
        command = resolve_capability_command(entities, "target_temperature", 22.5)
        self.assertEqual(
            command,
            {
                "domain": "climate",
                "service": "set_temperature",
                "service_data": {"entity_id": "climate.mock_thermostat_01", "temperature": 22.5},
            },
        )

    def test_thermostat_mode_write_maps_fan_back_to_ha_fan_only(self):
        entities = [_entity("climate.mock_thermostat_01", "heat", {})]
        command = resolve_capability_command(entities, "thermostat_mode", "fan")
        self.assertEqual(command["service_data"]["hvac_mode"], "fan_only")


class CctLightCapabilityTests(unittest.TestCase):
    """Mirrors scripts/mock_mqtt_devices.py::add_cct_light - brightness + Kelvin color temp."""

    def test_cct_light_exposes_dim_and_light_temperature_in_kelvin(self):
        entities = [
            _entity(
                "light.mock_cct_01",
                "on",
                {
                    "brightness": 255,
                    "color_temp_kelvin": 4000,
                    "supported_color_modes": ["brightness", "color_temp"],
                    "color_mode": "color_temp",
                },
            ),
        ]

        capability_ids, obj = build_capabilities(entities)

        self.assertIn("light_temperature", capability_ids)
        self.assertEqual(obj["light_temperature"]["value"], 4000)
        self.assertEqual(obj["light_temperature"]["unit"], "K")
        # Ingen RGB-støtte -> ingen hue/saturation/mode-capabilities
        self.assertNotIn("light_hue", capability_ids)
        self.assertNotIn("light_mode", capability_ids)

    def test_falls_back_to_mireds_conversion_when_kelvin_attribute_missing(self):
        entities = [_entity("light.mock_cct_01", "on", {"color_temp": 250, "supported_color_modes": ["color_temp"]})]
        _, obj = build_capabilities(entities)
        self.assertEqual(obj["light_temperature"]["value"], 4000)  # 1_000_000 / 250

    def test_light_temperature_write_clamps_to_valid_kelvin_range(self):
        entities = [_entity("light.mock_cct_01", "on", {})]
        command = resolve_capability_command(entities, "light_temperature", 9000)
        self.assertEqual(command["service_data"]["color_temp_kelvin"], 6500)


class RgbLightCapabilityTests(unittest.TestCase):
    """Mirrors scripts/mock_mqtt_devices.py::add_rgb_light / add_rgbw_light / add_rgbcct_light."""

    def test_rgb_light_exposes_hue_and_saturation_from_hs_color(self):
        entities = [
            _entity(
                "light.mock_rgb_01",
                "on",
                {"brightness": 255, "hs_color": [120.0, 50.0], "supported_color_modes": ["brightness", "rgb"]},
            ),
        ]
        capability_ids, obj = build_capabilities(entities)
        self.assertIn("light_hue", capability_ids)
        self.assertIn("light_saturation", capability_ids)
        self.assertAlmostEqual(obj["light_hue"]["value"], 120 / 360, places=2)
        self.assertAlmostEqual(obj["light_saturation"]["value"], 0.5, places=2)
        self.assertNotIn("light_mode", capability_ids)  # ingen color_temp-støtte på ren RGB

    def test_rgb_light_derives_hue_saturation_from_raw_rgb_when_hs_color_absent(self):
        entities = [_entity("light.mock_rgb_01", "on", {"rgb_color": [255, 0, 0], "supported_color_modes": ["rgb"]})]
        _, obj = build_capabilities(entities)
        self.assertAlmostEqual(obj["light_hue"]["value"], 0.0, places=2)
        self.assertAlmostEqual(obj["light_saturation"]["value"], 1.0, places=2)

    def test_rgbcct_light_exposes_light_mode_when_both_color_and_temperature_supported(self):
        entities = [
            _entity(
                "light.mock_rgbcct_01",
                "on",
                {
                    "brightness": 200,
                    "rgb_color": [255, 128, 64],
                    "color_temp_kelvin": 4000,
                    "color_mode": "color_temp",
                    "supported_color_modes": ["brightness", "rgb", "color_temp"],
                },
            ),
        ]
        capability_ids, obj = build_capabilities(entities)
        self.assertIn("light_mode", capability_ids)
        self.assertEqual(obj["light_mode"]["value"], "temperature")
        self.assertFalse(obj["light_mode"]["setable"])  # v1: kun lesbar, se kommentar i capabilities.py

    def test_hue_write_preserves_current_saturation_and_sends_hs_color(self):
        entities = [_entity("light.mock_rgb_01", "on", {"hs_color": [120.0, 50.0]})]
        command = resolve_capability_command(entities, "light_hue", 0.0)
        self.assertEqual(command["domain"], "light")
        self.assertEqual(command["service_data"]["entity_id"], "light.mock_rgb_01")
        self.assertEqual(command["service_data"]["hs_color"], [0.0, 50.0])


class SensorAndBinarySensorCapabilityTests(unittest.TestCase):
    def test_unmapped_sensor_device_class_is_skipped_quietly(self):
        entities = [_entity("sensor.mock_unknown_01", "3", {"device_class": "something_unmapped"})]
        capability_ids, _ = build_capabilities(entities)
        self.assertEqual(capability_ids, [])

    def test_binary_sensor_maps_known_device_classes(self):
        entities = [_entity("binary_sensor.door_01", "on", {"device_class": "door"})]
        _, obj = build_capabilities(entities)
        self.assertIn("alarm_contact", obj)
        self.assertTrue(obj["alarm_contact"]["value"])
        self.assertFalse(obj["alarm_contact"]["setable"])

    def test_binary_sensor_falls_back_to_alarm_generic_for_unknown_device_class(self):
        entities = [_entity("binary_sensor.mystery_01", "off", {"device_class": "something_new"})]
        _, obj = build_capabilities(entities)
        self.assertIn("alarm_generic", obj)
        self.assertFalse(obj["alarm_generic"]["value"])


class UnsupportedCapabilityWriteTests(unittest.TestCase):
    def test_raises_capability_error_for_unknown_capability_id(self):
        with self.assertRaises(CapabilityError):
            resolve_capability_command([_entity("light.x", "on", {})], "not_a_real_capability", 1)

    def test_raises_capability_error_when_no_matching_entity_domain_present(self):
        with self.assertRaises(CapabilityError):
            resolve_capability_command([_entity("sensor.x", "1", {})], "dim", 0.5)


class DevicePayloadIntegrationTests(unittest.TestCase):
    """End-to-end via build_device_payloads (samme inngang som main.py bruker) for én enhet
    med flere entiteter - bekrefter at class/capabilities/capabilities_obj kommer med additivt
    ved siden av de eldre feltene, uten å endre dem."""

    def test_device_payload_includes_class_and_capabilities_alongside_legacy_fields(self):
        device_registry = [{"id": "dev-1", "name": "Stue lampe", "manufacturer": "Namron", "model": "Dimmer"}]
        entity_registry = [
            {"entity_id": "light.stue_lampe", "device_id": "dev-1", "platform": "mqtt", "unique_id": "stue_lampe", "original_name": "Stue lampe"},
            {"entity_id": "sensor.stue_lampe_power_w", "device_id": "dev-1", "platform": "mqtt", "unique_id": "stue_lampe_power", "original_name": "Stue lampe Power"},
        ]
        states = [
            {"entity_id": "light.stue_lampe", "state": "on", "attributes": {"friendly_name": "Stue lampe", "brightness": 128}},
            {"entity_id": "sensor.stue_lampe_power_w", "state": "4.2", "attributes": {"device_class": "power", "unit_of_measurement": "W"}},
        ]

        result = build_device_payloads(device_registry, entity_registry, states)
        device = result[0]

        # Eldre felt uendret
        self.assertEqual(device["state"], "on")
        self.assertEqual(device["brightness"], 128)
        # Nye felt lagt til
        self.assertEqual(device["class"], "light")
        self.assertIn("dim", device["capabilities"])
        self.assertIn("measure_power", device["capabilities"])
        self.assertEqual(device["capabilities_obj"]["dim"]["value"], round(128 / 255, 2))


class RemoteClassTests(unittest.TestCase):
    """Batteridrevne brytere (Namron 4512793/4512798) har bare config/diagnostic-entiteter -
    knappene er ZHA device triggers. De skal bli `remote`, ikke `sensor`."""

    @staticmethod
    def _payload(entities):
        device_registry = [{"id": "dev-r", "name": "Bryter", "manufacturer": "Namron", "model": "Simplify trådløs bryter"}]
        entity_registry = [
            {"entity_id": eid, "device_id": "dev-r", "platform": "zha", "unique_id": eid, "entity_category": cat}
            for eid, cat, _ in entities
        ]
        states = [{"entity_id": eid, "state": "100", "attributes": attrs} for eid, _, attrs in entities]
        (device,) = build_device_payloads(device_registry, entity_registry, states)
        return device

    def test_battery_only_device_is_remote(self):
        device = self._payload([
            ("sensor.bryter_batteri", "diagnostic", {"device_class": "battery", "unit_of_measurement": "%"}),
            ("button.bryter_identifiser", "diagnostic", {"device_class": "identify"}),
            ("number.bryter_steg", "config", {"min": 1, "max": 100}),
        ])
        self.assertEqual(device["class"], "remote")
        self.assertIn("Trippeltrykk", device["wake_hint"])
        self.assertIsNone(device["sync_error"])

    def test_sensor_with_measurement_stays_sensor(self):
        device = self._payload([
            ("sensor.ute_temperatur", None, {"device_class": "temperature", "unit_of_measurement": "°C"}),
            ("sensor.ute_batteri", "diagnostic", {"device_class": "battery", "unit_of_measurement": "%"}),
        ])
        self.assertEqual(device["class"], "sensor")


if __name__ == "__main__":
    unittest.main()


class ThermostatRegulatorModeTests(unittest.TestCase):
    """Namron-termostat i «Effektregulator»-modus: appen skal få %-velger, ikke temperatur."""

    def _entities(self, mode="Effektregulator", level="40", disabled_by=None):
        climate = _entity("climate.th", "heat", {"temperature": 21.0, "current_temperature": 20.0})
        control_mode = {
            **_entity("select.th_styremodus", mode, {"options": ["Termostat", "Effektregulator"]}),
            "entity_category": "config", "translation_key": "namron_control_mode",
        }
        regulator = {
            **_entity("number.th_effektregulator_niva", level, {"min": 10, "max": 100, "step": 10}),
            "entity_category": "config", "translation_key": "regulator_percentage",
            "disabled_by": disabled_by,
        }
        return [climate, control_mode, regulator]

    def test_regulator_mode_exposes_regulator_level(self):
        ids, obj = build_capabilities(self._entities())
        self.assertIn("regulator_level", ids)
        self.assertIn("target_temperature", ids)
        self.assertEqual(obj["regulator_level"]["value"], 40)
        self.assertEqual((obj["regulator_level"]["min"], obj["regulator_level"]["max"]), (10, 100))
        self.assertTrue(obj["regulator_level"]["setable"])

    def test_thermostat_mode_has_no_regulator_level(self):
        ids, _ = build_capabilities(self._entities(mode="Termostat"))
        self.assertNotIn("regulator_level", ids)

    def test_disabled_level_entity_is_read_only(self):
        _, obj = build_capabilities(self._entities(disabled_by="integration"))
        self.assertIsNone(obj["regulator_level"]["value"])
        self.assertFalse(obj["regulator_level"]["setable"])
        with self.assertRaises(CapabilityError):
            resolve_capability_command(self._entities(disabled_by="integration"), "regulator_level", 50)

    def test_write_snaps_to_step_and_targets_number_entity(self):
        command = resolve_capability_command(self._entities(), "regulator_level", 57)
        self.assertEqual(
            command,
            {
                "domain": "number",
                "service": "set_value",
                "service_data": {"entity_id": "number.th_effektregulator_niva", "value": 60},
            },
        )

    def test_write_rejected_outside_regulator_mode(self):
        with self.assertRaises(CapabilityError):
            resolve_capability_command(self._entities(mode="Termostat"), "regulator_level", 50)

    def test_out_of_range_level_is_reported_as_no_value(self):
        _, obj = build_capabilities(self._entities(level="0"))
        self.assertIsNone(obj["regulator_level"]["value"])
        self.assertTrue(obj["regulator_level"]["setable"])

    def test_switching_mode_toggles_regulator_level(self):
        ids_regulator, _ = build_capabilities(self._entities(mode="Effektregulator"))
        ids_thermostat, _ = build_capabilities(self._entities(mode="Termostat"))
        self.assertIn("regulator_level", ids_regulator)
        self.assertNotIn("regulator_level", ids_thermostat)

    def test_sensor_level_is_read_only(self):
        """4512758/59 (T7E): nivået er PI Heating Demand-sensoren - kan leses, ikke skrives."""
        entities = self._entities()
        entities[2] = {
            **_entity("sensor.th_effektregulator_niva", "60", {"unit_of_measurement": "%"}),
            "entity_category": "diagnostic", "translation_key": "regulator_percentage",
        }
        _, obj = build_capabilities(entities)
        self.assertEqual(obj["regulator_level"]["value"], 60)
        self.assertFalse(obj["regulator_level"]["setable"])
        with self.assertRaises(CapabilityError):
            resolve_capability_command(entities, "regulator_level", 50)


class BatterySensorStatusTests(unittest.TestCase):
    """Namron-sensorer (4512762-65): batteri og sabotasje er `diagnostic` i ZHA, men skal
    likevel bli capabilities - og automasjoner skal treffe riktig entitet per device_class."""

    @staticmethod
    def _diag(entity_id, state, device_class):
        return {**_entity(entity_id, state, {"device_class": device_class}), "entity_category": "diagnostic"}

    def _door(self):
        return [
            _entity("binary_sensor.dor_apning", "off", {"device_class": "opening"}),
            self._diag("binary_sensor.dor_sabotasje", "on", "tamper"),
            self._diag("sensor.dor_batteri", "87", "battery"),
            self._diag("sensor.dor_rssi", "-70", "signal_strength"),
        ]

    def _climate_sensor(self):
        return [
            _entity("sensor.bad_temperatur", "21.5", {"device_class": "temperature"}),
            _entity("sensor.bad_fuktighet", "64", {"device_class": "humidity"}),
            self._diag("sensor.bad_batteri", "100", "battery"),
        ]

    def test_door_sensor_gets_contact_tamper_and_battery(self):
        ids, obj = build_capabilities(self._door())
        self.assertEqual(ids, ["alarm_contact", "alarm_tamper", "measure_battery"])
        self.assertFalse(obj["alarm_contact"]["value"])
        self.assertTrue(obj["alarm_tamper"]["value"])
        self.assertEqual(obj["measure_battery"]["value"], 87.0)

    def test_status_entities_do_not_change_device_class(self):
        device_registry = [{"id": "dev-d", "name": "Dør", "manufacturer": "Namron", "model": "Zigbee dør-/vindussensor"}]
        entities = self._door()
        entity_registry = [
            {"entity_id": e["entity_id"], "device_id": "dev-d", "platform": "zha", "unique_id": e["entity_id"],
             "entity_category": e.get("entity_category")}
            for e in entities
        ]
        states = [{"entity_id": e["entity_id"], "state": e["state"], "attributes": e["attributes"]} for e in entities]
        (device,) = build_device_payloads(device_registry, entity_registry, states)
        self.assertEqual(device["class"], "alarm_sensor")
        self.assertEqual(device["state"], "off")

    def test_watch_picks_entity_by_device_class(self):
        from app.capabilities import resolve_capability_watch

        self.assertEqual(
            resolve_capability_watch(self._climate_sensor(), "measure_humidity").entity_id, "sensor.bad_fuktighet"
        )
        self.assertEqual(
            resolve_capability_watch(self._climate_sensor(), "measure_temperature").entity_id, "sensor.bad_temperatur"
        )
        self.assertEqual(resolve_capability_watch(self._door(), "alarm_contact").entity_id, "binary_sensor.dor_apning")

    def test_watch_finds_diagnostic_status_entities(self):
        from app.capabilities import resolve_capability_watch

        self.assertEqual(resolve_capability_watch(self._door(), "alarm_tamper").entity_id, "binary_sensor.dor_sabotasje")
        self.assertEqual(resolve_capability_watch(self._door(), "measure_battery").entity_id, "sensor.dor_batteri")

    def test_watch_rejects_capability_the_device_does_not_have(self):
        from app.capabilities import resolve_capability_watch

        with self.assertRaises(CapabilityError):
            resolve_capability_watch(self._door(), "alarm_water")


class MotionLastDetectionTests(unittest.TestCase):
    """Bevegelsessensor 4512763: quirkens `last_motion` (diagnostikk, HA timestamp) blir
    capability `last_motion` med ISO-tid i UTC - og aldri en innstilling."""

    @staticmethod
    def _entities(last="2026-12-02T09:15:30+00:00"):
        return [
            _entity("binary_sensor.gang_bevegelse", "off", {"device_class": "motion"}),
            {
                **_entity("sensor.gang_siste_bevegelse", last, {"device_class": "timestamp"}),
                "entity_category": "diagnostic",
                "translation_key": "last_motion",
            },
            {**_entity("sensor.gang_batteri", "84", {"device_class": "battery"}), "entity_category": "diagnostic"},
        ]

    def test_last_motion_is_iso_utc_timestamp(self):
        ids, obj = build_capabilities(self._entities("2026-12-02T10:15:30+01:00"))
        self.assertEqual(ids, ["alarm_motion", "last_motion", "measure_battery"])
        self.assertEqual(obj["last_motion"]["value"], "2026-12-02T09:15:30+00:00")
        self.assertEqual(obj["last_motion"]["type"], "timestamp")
        self.assertEqual(obj["last_motion"]["title"], "Siste bevegelse")
        self.assertFalse(obj["last_motion"]["setable"])

    def test_no_detection_yet_gives_null(self):
        for state in ("unknown", "unavailable", None, "ikke-en-dato"):
            _, obj = build_capabilities(self._entities(state))
            self.assertIsNone(obj["last_motion"]["value"], state)

    def test_timestamp_sensor_without_quirk_key_is_ignored(self):
        entities = self._entities()
        entities[1]["translation_key"] = "last_seen"
        ids, _ = build_capabilities(entities)
        self.assertNotIn("last_motion", ids)

    def test_last_motion_not_listed_as_setting(self):
        from app.device_settings import build_settings

        ids = {s["id"] for s in build_settings(self._entities())}
        self.assertNotIn("last_motion", ids)


class ThermostatPresetTests(unittest.TestCase):
    def _entities(self, state="Hjem"):
        climate = _entity("climate.th", "heat", {"temperature": 21.0})
        work_mode = {
            **_entity("select.th_arbeidsmodus", state, {"options": ["Manuell", "Hjem", "Borte", "Natt", "Ferie"]}),
            "entity_category": None, "translation_key": "work_mode",
        }
        return [climate, work_mode]

    def test_exposes_work_mode_as_thermostat_preset(self):
        ids, obj = build_capabilities(self._entities())
        self.assertIn("thermostat_preset", ids)
        self.assertEqual(obj["thermostat_preset"]["value"], "Hjem")
        self.assertEqual(len(obj["thermostat_preset"]["options"]), 5)
        self.assertTrue(obj["thermostat_preset"]["setable"])

    def test_write_selects_option(self):
        command = resolve_capability_command(self._entities(), "thermostat_preset", "Borte")
        self.assertEqual(command["service"], "select_option")
        self.assertEqual(command["service_data"]["option"], "Borte")

    def test_rejects_unknown_option(self):
        with self.assertRaises(CapabilityError):
            resolve_capability_command(self._entities(), "thermostat_preset", "Sommer")
