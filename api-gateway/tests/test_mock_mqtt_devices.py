import json
import sys
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.mock_mqtt_devices as mock_mqtt_devices


class MockMqttDeviceTests(TestCase):
    def setUp(self):
        mock_mqtt_devices._LAST_NON_ZERO_BRIGHTNESS.clear()

    def test_handle_command_parses_json_brightness_and_state(self):
        client = Mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/set",
            '{"state":"ON","brightness":180}',
        )

        published = [call.args[0] for call in client.publish.call_args_list]
        self.assertIn("namron/mock/mock_dimmer_01/state", published)
        self.assertIn("namron/mock/mock_dimmer_01/brightness/state", published)

        state_call = next(call for call in client.publish.call_args_list if call.args[0] == "namron/mock/mock_dimmer_01/state")
        self.assertEqual(state_call.args[1], "ON")

        brightness_call = next(call for call in client.publish.call_args_list if call.args[0] == "namron/mock/mock_dimmer_01/brightness/state")
        self.assertEqual(brightness_call.args[1], "180")

    def test_handle_command_does_not_force_off_when_brightness_changes(self):
        client = Mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/set",
            '{"state":"ON","brightness":180}',
        )

        state_calls = [
            call.args[1]
            for call in client.publish.call_args_list
            if call.args[0] == "namron/mock/mock_dimmer_01/state"
        ]
        self.assertNotIn("OFF", state_calls)
        self.assertIn("ON", state_calls)

    def test_handle_command_does_not_turn_light_back_on_after_off(self):
        client = Mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/set",
            '{"state":"OFF"}',
        )

        state_calls = [
            call.args[1]
            for call in client.publish.call_args_list
            if call.args[0] == "namron/mock/mock_dimmer_01/state"
        ]
        self.assertNotIn("ON", state_calls)
        self.assertIn("OFF", state_calls)

    def test_handle_command_handles_direct_brightness_topic(self):
        client = Mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/brightness/set",
            "20",
        )

        brightness_calls = [
            call.args[1]
            for call in client.publish.call_args_list
            if call.args[0] == "namron/mock/mock_dimmer_01/brightness/state"
        ]
        self.assertIn("20", brightness_calls)

    def test_handle_command_remembers_last_brightness_when_turning_on_without_brightness(self):
        client = Mock()
        mock_mqtt_devices._LAST_NON_ZERO_BRIGHTNESS.clear()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/set",
            '{"state":"ON","brightness":51}',
        )
        client.publish.reset_mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_dimmer_01/set",
            '{"state":"ON"}',
        )

        brightness_calls = [
            call.args[1]
            for call in client.publish.call_args_list
            if call.args[0] == "namron/mock/mock_dimmer_01/brightness/state"
        ]
        self.assertIn("51", brightness_calls)

    def test_reset_mock_broker_state_clears_temperature_and_brightness_topics(self):
        client = Mock()

        mock_mqtt_devices.reset_mock_broker_state(client)

        published = [(call.args[0], call.args[1], call.kwargs.get("retain")) for call in client.publish.call_args_list]
        self.assertIn(("namron/mock/mock_dimmer_01/set", "", True), published)
        self.assertIn(("namron/mock/mock_dimmer_01/brightness/state", "", True), published)
        self.assertIn(("namron/mock/mock_thermostat_01/temperature/state", "", True), published)
        self.assertIn(("namron/mock/mock_thermostat_01/target_temperature/state", "", True), published)
        self.assertIn(("namron/mock/mock_thermostat_01/temperature/set", "", True), published)

    def test_handle_command_ignores_zero_color_temp(self):
        client = Mock()

        mock_mqtt_devices.handle_command(
            client,
            "namron/mock/mock_cct_01/color_temp/set",
            "0",
        )

        published = [call.args[0] for call in client.publish.call_args_list]
        self.assertNotIn("namron/mock/mock_cct_01/color_temp/state", published)

    def test_discovery_payloads_explicitly_define_brightness_and_target_temperature(self):
        client = Mock()

        mock_mqtt_devices.add_dimmer(client, 1)
        mock_mqtt_devices.add_thermostat(client, 1)

        discovery_calls = [
            call for call in client.publish.call_args_list
            if call.args[0] in {
                "homeassistant/light/mock_dimmer_01/config",
                "homeassistant/climate/mock_thermostat_01/config",
            }
        ]
        self.assertEqual(len(discovery_calls), 2)

        dimmer_payload = json.loads(discovery_calls[0].args[1])
        self.assertNotIn("schema", dimmer_payload)
        self.assertEqual(dimmer_payload["brightness_scale"], 255)

        thermostat_payload = json.loads(discovery_calls[1].args[1])
        self.assertEqual(thermostat_payload["target_temperature_state_topic"], "namron/mock/mock_thermostat_01/target_temperature/state")
        self.assertEqual(thermostat_payload["target_temperature_command_topic"], "namron/mock/mock_thermostat_01/target_temperature/set")

    def test_reset_mock_broker_state_keeps_discovery_configs(self):
        client = Mock()

        mock_mqtt_devices.reset_mock_broker_state(client)

        published = [call.args[0] for call in client.publish.call_args_list]
        self.assertNotIn("homeassistant/light/mock_dimmer_01/config", published)
        self.assertNotIn("homeassistant/switch/mock_relay_01/config", published)
        self.assertNotIn("homeassistant/climate/mock_thermostat_01/config", published)


if __name__ == "__main__":
    import unittest
    unittest.main()
