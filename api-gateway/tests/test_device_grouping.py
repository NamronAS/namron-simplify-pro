import unittest

from app.ha_client import build_device_payloads


class DeviceGroupingTests(unittest.TestCase):
    def test_device_payload_groups_entities_and_keeps_device_context(self):
        device_registry = [
            {
                "id": "dev-1",
                "name_by_user": "Living Room",
                "name": "Living Room",
                "identifiers": [["test", "light1"]],
                "manufacturer": "Test",
                "model": "Lamp",
                "sw_version": "1.0",
                "area_id": "area-1",
                "config_entries": ["cfg-1"],
            },
            {
                "id": "dev-2",
                "name_by_user": "Bathroom",
                "name": "Bathroom",
                "identifiers": [["test", "sensor1"]],
                "manufacturer": "Test",
                "model": "Sensor",
                "sw_version": "2.0",
                "area_id": "area-2",
                "config_entries": ["cfg-2"],
            },
        ]
        entity_registry = [
            {"entity_id": "light.lamp", "device_id": "dev-1", "platform": "test", "unique_id": "lamp", "original_name": "Lamp"},
            {"entity_id": "sensor.temp", "device_id": "dev-1", "platform": "test", "unique_id": "temp", "original_name": "Temp"},
            {"entity_id": "sensor.humidity", "device_id": "dev-2", "platform": "test", "unique_id": "humidity", "original_name": "Humidity"},
            {"entity_id": "binary_sensor.motion", "device_id": "dev-2", "platform": "test", "unique_id": "motion", "original_name": "Motion"},
            {"entity_id": "switch.unrelated", "device_id": None, "platform": "test", "unique_id": "unrelated", "original_name": "Unrelated"},
        ]
        states = [
            {"entity_id": "light.lamp", "state": "on", "attributes": {"friendly_name": "Lamp", "supported_features": 1}},
            {"entity_id": "sensor.temp", "state": "21.5", "attributes": {"unit_of_measurement": "°C", "friendly_name": "Temp"}},
            {"entity_id": "sensor.humidity", "state": "40", "attributes": {"unit_of_measurement": "%", "friendly_name": "Humidity"}},
            {"entity_id": "binary_sensor.motion", "state": "off", "attributes": {"friendly_name": "Motion"}},
            {"entity_id": "switch.unrelated", "state": "on", "attributes": {"friendly_name": "Unrelated"}},
        ]

        result = build_device_payloads(device_registry, entity_registry, states)

        self.assertEqual(len(result), 2)
        device = next(item for item in result if item["id"] == "dev-1")
        self.assertEqual(device["entity_count"], 2)
        self.assertEqual([entity["entity_id"] for entity in device["entities"]], ["light.lamp", "sensor.temp"])
        self.assertEqual(device["entities"][0]["state"], "on")
        self.assertEqual(device["state"], "on")
        self.assertNotIn("switch.unrelated", [entity["entity_id"] for entity in device["entities"]])

    def test_device_payload_exposes_light_brightness_and_temperature_map(self):
        device_registry = [{
            "id": "dev-1",
            "name": "Office",
            "manufacturer": "Test",
            "model": "Light",
        }]
        entity_registry = [
            {"entity_id": "light.office", "device_id": "dev-1", "platform": "test", "unique_id": "office", "original_name": "Office"},
            {"entity_id": "climate.office", "device_id": "dev-1", "platform": "test", "unique_id": "office_climate", "original_name": "Office climate"},
        ]
        states = [
            {"entity_id": "light.office", "state": "on", "attributes": {"friendly_name": "Office", "brightness": 128}},
            {"entity_id": "climate.office", "state": "heat", "attributes": {"friendly_name": "Office climate", "current_temperature": 21.5, "temperature": 22.0, "hvac_mode": "heat"}},
        ]

        result = build_device_payloads(device_registry, entity_registry, states)
        device = result[0]
        self.assertEqual(device["state"], "on")
        self.assertEqual(device["brightness"], 128)
        self.assertEqual(device["current_temperature"], 21.5)
        self.assertEqual(device["target_temperature"], 22.0)
        self.assertEqual(device["hvac_mode"], "heat")


if __name__ == "__main__":
    unittest.main()
