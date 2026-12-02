"""Enhetsinnstillinger: config-/diagnostic-entiteter -> `device.settings[]` og skriving tilbake.

Fixture-entitetene er hentet fra en ekte Namron 4512795 på Pi-riggen (via ZHA-quirken).
"""

import unittest
from unittest.mock import AsyncMock

import app.main as main
from app.capabilities import build_capabilities, resolve_capability_command
from app.device_settings import (
    SettingError,
    build_settings,
    pending_setting_ids,
    resolve_setting_command,
    sync_error_for,
    wake_hint_for,
)
from app.ha_client import build_device_payloads


def _e(entity_id, category, state, attrs=None, **extra):
    return {"entity_id": entity_id, "entity_category": category, "state": state, "attributes": attrs or {}, **extra}


ENTITIES = [
    _e("climate.t_termostat", None, "heat", {"temperature": 22.0, "hvac_modes": ["off", "heat"]}),
    _e("button.t_identifiser", "diagnostic", "unknown", {"device_class": "identify"}, original_name="Identifiser"),
    _e("update.t_fastvare", "config", "off", original_name="Fastvare"),
    _e("number.t_hysteresis", "config", "5.0", {"min": 0.5, "max": 5, "step": 0.5, "unit_of_measurement": "°C"},
       original_name="Hysterese", translation_key="hysteresis"),
    _e("select.t_theme", "config", "Mørk", {"options": ["Mørk", "Lys"]}, original_name="Tema", translation_key="theme"),
    _e("switch.t_display_time", "config", "on", original_name="Skjerm aktiv: klokke", translation_key="display_active_time"),
    _e("switch.t_frost", "config", "unavailable", original_name="Frostbeskyttelse", translation_key="frost_protection"),
    _e("button.t_sync_time", "config", "unknown", original_name="Synk tid", translation_key="sync_time"),
    _e("number.t_new_pin", "config", None, original_name="Ny PIN", translation_key="pin_new", disabled_by="integration"),
    _e("binary_sensor.t_fault", "diagnostic", "off", original_name="Feil", translation_key="fault"),
    _e("sensor.t_mcu", "diagnostic", "1.2.0", original_name="MCU-versjon", translation_key="mcu_version"),
    _e("sensor.t_rssi", "diagnostic", "-61", {"unit_of_measurement": "dBm"}, original_name="RSSI", translation_key="rssi"),
]


def _by_id(settings):
    return {s["id"]: s for s in settings}


def _rotary_entities(pending="ingen", error="ingen"):
    return [
        _e("number.v_steg_opp", "config", "10", {"min": 1, "max": 100, "step": 1, "unit_of_measurement": "%"},
           original_name="Steg lysstyrke opp", translation_key="namron_level_up_step"),
        _e("number.v_steg_ned", "config", "5", {"min": 1, "max": 100, "step": 1, "unit_of_measurement": "%"},
           original_name="Steg lysstyrke ned", translation_key="namron_level_down_step"),
        _e("sensor.v_venter", "diagnostic", pending, original_name="Venter på enheten",
           translation_key="pending_settings"),
        _e("sensor.v_synkfeil", "diagnostic", error, original_name="Synkfeil", translation_key="sync_error"),
    ]


class SyncStatusTests(unittest.TestCase):
    def test_status_sensors_are_not_settings(self):
        ids = {s["id"] for s in build_settings(_rotary_entities())}
        self.assertEqual(ids, {"namron_level_up_step", "namron_level_down_step"})

    def test_pending_flag_per_setting(self):
        settings = {s["id"]: s for s in build_settings(_rotary_entities(pending="namron_level_up_step"))}
        self.assertTrue(settings["namron_level_up_step"]["pending"])
        self.assertFalse(settings["namron_level_down_step"]["pending"])

    def test_nothing_pending(self):
        for state in ("ingen", "unknown", "unavailable", ""):
            self.assertEqual(pending_setting_ids(_rotary_entities(pending=state)), set(), state)
        self.assertFalse(any(s["pending"] for s in build_settings(ENTITIES)))

    def test_sync_error(self):
        self.assertIsNone(sync_error_for(_rotary_entities()))
        self.assertIsNone(sync_error_for(ENTITIES))
        error = "Steg lysstyrke opp ble avvist av enheten (INVALID_VALUE)"
        self.assertEqual(sync_error_for(_rotary_entities(error=error)), error)

    def test_status_sensor_cannot_be_written(self):
        with self.assertRaises(KeyError):
            resolve_setting_command(_rotary_entities(), "pending_settings", 1)


class WakeHintTests(unittest.TestCase):
    def test_sleepy_namron_remotes_have_wake_hint(self):
        for model in ("Simplify vribryter", "Simplify trådløs bryter"):
            self.assertIn("Trippeltrykk", wake_hint_for(model), model)

    def test_other_devices_have_none(self):
        for model in (None, "", "4512795", "Simplify Smart puck dimmer"):
            self.assertIsNone(wake_hint_for(model), model)


class HintTests(unittest.TestCase):
    def test_hint_set_for_known_setting(self):
        entity = _e("select.v_mode", "config", "Manuelt", {"options": ["Manuelt", "Automatisk"]},
                    original_name="Bytte lysstyrke/fargetemperatur", translation_key="namron_level_color_mode")
        (setting,) = build_settings([entity])
        self.assertIn("Manuelt:", setting["hint"])
        self.assertIn("Automatisk:", setting["hint"])

    def test_hint_none_by_default(self):
        for setting in build_settings(ENTITIES):
            self.assertIsNone(setting["hint"], setting["id"])


class BuildSettingsTests(unittest.TestCase):
    def setUp(self):
        self.settings = build_settings(ENTITIES)
        self.by_id = _by_id(self.settings)

    def test_includes_config_and_diagnostic_but_not_primary_identify_update_or_disabled(self):
        self.assertEqual(
            set(self.by_id),
            {"hysteresis", "theme", "display_active_time", "frost_protection", "sync_time", "fault", "mcu_version", "rssi"},
        )

    def test_config_first_then_diagnostic_alphabetically(self):
        self.assertEqual(
            [s["title"] for s in self.settings],
            ["Frostbeskyttelse", "Hysterese", "Skjerm aktiv: klokke", "Synk tid", "Tema", "Feil", "MCU-versjon", "RSSI"],
        )

    def test_number_setting(self):
        s = self.by_id["hysteresis"]
        self.assertEqual((s["type"], s["value"], s["min"], s["max"], s["step"], s["unit"]), ("number", 5, 0.5, 5, 0.5, "°C"))
        self.assertTrue(s["setable"])
        self.assertEqual(s["ui_component"], "stepper")

    def test_select_switch_button(self):
        self.assertEqual(self.by_id["theme"]["options"], [{"id": "Mørk", "title": "Mørk"}, {"id": "Lys", "title": "Lys"}])
        self.assertEqual(self.by_id["theme"]["value"], "Mørk")
        self.assertIs(self.by_id["display_active_time"]["value"], True)
        self.assertEqual(self.by_id["sync_time"]["type"], "action")

    def test_number_outside_its_range_has_no_value(self):
        (s,) = build_settings([
            _e("number.t_floor", "config", "0.0", {"min": 25, "max": 40, "step": 0.5}, translation_key="floor_temperature_limit"),
        ])
        self.assertIsNone(s["value"])
        self.assertTrue(s["available"])

    def test_unavailable_setting(self):
        s = self.by_id["frost_protection"]
        self.assertFalse(s["available"])
        self.assertIsNone(s["value"])

    def test_diagnostics_are_read_only(self):
        self.assertFalse(self.by_id["fault"]["setable"])
        self.assertIs(self.by_id["fault"]["value"], False)
        self.assertEqual(self.by_id["mcu_version"]["value"], "1.2.0")
        self.assertEqual((self.by_id["rssi"]["value"], self.by_id["rssi"]["unit"]), (-61, "dBm"))

    def test_ids_without_translation_key_are_slugged_and_unique(self):
        settings = build_settings([
            _e("switch.a", "config", "on", original_name="Gulvføler på"),
            _e("switch.b", "config", "on", original_name="Gulvføler på"),
        ])
        self.assertEqual([s["id"] for s in settings], ["gulvfoler_pa", "gulvfoler_pa_2"])


class ResolveSettingCommandTests(unittest.TestCase):
    def test_number(self):
        cmd = resolve_setting_command(ENTITIES, "hysteresis", 1.5)
        self.assertEqual(cmd, {"domain": "number", "service": "set_value", "service_data": {"entity_id": "number.t_hysteresis", "value": 1.5}})

    def test_number_out_of_range(self):
        with self.assertRaises(SettingError):
            resolve_setting_command(ENTITIES, "hysteresis", 6)

    def test_select_and_invalid_option(self):
        cmd = resolve_setting_command(ENTITIES, "theme", "Lys")
        self.assertEqual(cmd["service_data"], {"entity_id": "select.t_theme", "option": "Lys"})
        with self.assertRaises(SettingError):
            resolve_setting_command(ENTITIES, "theme", "Blå")

    def test_switch_requires_bool(self):
        cmd = resolve_setting_command(ENTITIES, "display_active_time", False)
        self.assertEqual(cmd["service"], "turn_off")
        with self.assertRaises(SettingError):
            resolve_setting_command(ENTITIES, "display_active_time", "off")

    def test_button(self):
        self.assertEqual(resolve_setting_command(ENTITIES, "sync_time", None)["service"], "press")

    def test_read_only_unavailable_and_unknown(self):
        with self.assertRaises(SettingError):
            resolve_setting_command(ENTITIES, "fault", True)
        with self.assertRaises(SettingError):
            resolve_setting_command(ENTITIES, "frost_protection", True)
        with self.assertRaises(KeyError):
            resolve_setting_command(ENTITIES, "does_not_exist", 1)


class IdentifyButtonTests(unittest.TestCase):
    def test_diagnostic_identify_button_still_gives_button_capability(self):
        ids, _ = build_capabilities(ENTITIES)
        self.assertIn("button", ids)
        cmd = resolve_capability_command(ENTITIES, "button", True)
        self.assertEqual(cmd["service_data"]["entity_id"], "button.t_identifiser")


class DevicePayloadSettingsTests(unittest.TestCase):
    def test_payload_has_settings_from_registry_fields(self):
        device_registry = [{"id": "dev", "name": "T", "config_entries": []}]
        entity_registry = [
            {"entity_id": "climate.t", "device_id": "dev", "platform": "zha"},
            {"entity_id": "number.t_h", "device_id": "dev", "platform": "zha", "entity_category": "config",
             "translation_key": "hysteresis", "original_name": "Hysterese"},
            {"entity_id": "number.t_pin", "device_id": "dev", "platform": "zha", "entity_category": "config",
             "translation_key": "pin_new", "original_name": "Ny PIN", "disabled_by": "integration"},
        ]
        states = [
            {"entity_id": "climate.t", "state": "heat", "attributes": {}},
            {"entity_id": "number.t_h", "state": "2.0", "attributes": {"min": 0.5, "max": 5, "step": 0.5}},
        ]
        (device,) = build_device_payloads(device_registry, entity_registry, states)
        self.assertEqual([s["id"] for s in device["settings"]], ["hysteresis"])


class SettingRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig = (main.ha.get_devices, main.ha.call_service)
        device = {"id": "dev", "name": "T", "entities": ENTITIES, "settings": build_settings(ENTITIES)}
        main.ha.get_devices = AsyncMock(return_value=[device])
        main.ha.call_service = AsyncMock(return_value=[])

    async def asyncTearDown(self):
        main.ha.get_devices, main.ha.call_service = self._orig

    async def test_put_setting_calls_ha_and_returns_setting(self):
        body = main.SetDeviceSettingRequest(value="Lys")
        result = await main.set_device_setting_value("system-primary", "dev", "theme", body, user="admin")
        main.ha.call_service.assert_awaited_once_with("select", "select_option", {"entity_id": "select.t_theme", "option": "Lys"})
        self.assertEqual(result["id"], "theme")

    async def test_errors(self):
        with self.assertRaises(main.HTTPException) as ctx:
            await main.set_device_setting_value("system-primary", "dev", "nope", main.SetDeviceSettingRequest(value=1), user="admin")
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(main.HTTPException) as ctx:
            await main.set_device_setting_value("system-primary", "dev", "hysteresis", main.SetDeviceSettingRequest(value=99), user="admin")
        self.assertEqual(ctx.exception.status_code, 400)
        main.ha.call_service.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
