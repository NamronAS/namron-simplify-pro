#!/usr/bin/env python3
"""Publish mock device discovery payloads to MQTT so Home Assistant creates real devices.

Usage:
  python3 scripts/mock_mqtt_devices.py

Requires:
  pip install paho-mqtt

This is a temporary mock layer intended for local testing. It is easy to remove later by
removing this script and/or deleting the MQTT discovery topics.
"""

from __future__ import annotations

import json
from typing import Any

import paho.mqtt.client as mqtt

BROKER_HOST = "127.0.0.1"
BROKER_PORT = 1883
DISCOVERY_PREFIX = "homeassistant"
_LAST_NON_ZERO_BRIGHTNESS: dict[str, int] = {}


def device_info(name: str, identifiers: str, manufacturer: str = "Namron") -> dict[str, Any]:
    return {
        "identifiers": [identifiers],
        "name": name,
        "manufacturer": manufacturer,
        "model": "Mock Device",
    }


def publish_discovery(client: mqtt.Client, entity_type: str, unique_id: str, payload: dict[str, Any]) -> None:
    topic = f"{DISCOVERY_PREFIX}/{entity_type}/{unique_id}/config"
    client.publish(topic, json.dumps(payload), retain=True, qos=1)


def publish_state(client: mqtt.Client, topic: str, payload: Any) -> None:
    client.publish(topic, str(payload), retain=True, qos=1)


def remember_last_brightness(base: str, brightness: int | None) -> int | None:
    if brightness is None:
        return _LAST_NON_ZERO_BRIGHTNESS.get(base)

    normalized = max(0, min(255, int(brightness)))
    if normalized > 0:
        _LAST_NON_ZERO_BRIGHTNESS[base] = normalized
    return normalized


def clear_retained_topic(client: mqtt.Client, topic: str) -> None:
    client.publish(topic, "", retain=True, qos=1)


def reset_mock_broker_state(client: mqtt.Client) -> None:
    """Clear stale retained mock state topics without deleting the Home Assistant discovery config itself.

    Discovery payloads under homeassistant/<entity>/<unique_id>/config are the configuration that creates
    entities and must not be cleared while the system is running; only stale state and command topics should be
    reset to avoid reusing old values.
    """
    for idx in range(1, 5):
        for uid in [
            f"mock_dimmer_{idx:02d}",
            f"mock_relay_{idx:02d}",
            f"mock_thermostat_{idx:02d}",
            f"mock_cct_{idx:02d}",
        ]:
            for suffix in (
                "set",
                "state",
                "brightness/state",
                "brightness/set",
                "color_temp/state",
                "color_temp/set",
                "rgb/state",
                "rgb/set",
                "rgbw/state",
                "rgbw/set",
                "power_w/state",
                "energy_kwh/state",
                "hvac_mode/state",
                "hvac_mode/set",
                "temperature/state",
                "temperature/set",
                "target_temperature/state",
                "target_temperature/set",
                "current_temperature/state",
            ):
                clear_retained_topic(client, f"namron/mock/{uid}/{suffix}")

    for uid in ("mock_rgb_01", "mock_rgbw_01", "mock_rgbcct_01"):
        for suffix in (
            "set",
            "state",
            "brightness/state",
            "color_temp/state",
            "rgb/state",
            "rgbw/state",
            "power_w/state",
            "energy_kwh/state",
        ):
            clear_retained_topic(client, f"namron/mock/{uid}/{suffix}")


def trigger_state_change(client: mqtt.Client, base: str, *, state_topic: str = "state", forced_state: str = "ON") -> None:
    """Force a fresh state publication without turning the light back on after it was intentionally powered off.

    Publishing an OFF message immediately before ON is what causes mock dimmers to appear as if they
    re-powered themselves. HA still sees the state transition and updates the UI without needing a fake flip.
    """
    publish_state(client, f"{base}/{state_topic}", forced_state)


def set_light_state(client: mqtt.Client, base: str, *, state: str | None = None, brightness: int | None = None, color_temp: int | None = None, rgb: str | None = None, rgbw: str | None = None) -> None:
    if state is not None:
        publish_state(client, f"{base}/state", state)
    if brightness is not None:
        publish_state(client, f"{base}/brightness/state", max(0, min(255, brightness)))
    if color_temp is not None:
        publish_state(client, f"{base}/color_temp/state", max(2000, min(6500, color_temp)))
    if rgb is not None:
        publish_state(client, f"{base}/rgb/state", rgb)
    if rgbw is not None:
        publish_state(client, f"{base}/rgbw/state", rgbw)


def command_base(topic: str) -> str:
    if topic.endswith("/brightness/set"):
        return topic.rsplit("/brightness", 1)[0]
    if topic.endswith("/color_temp/set"):
        return topic.rsplit("/color_temp", 1)[0]
    if topic.endswith("/rgb/set"):
        return topic.rsplit("/rgb", 1)[0]
    if topic.endswith("/rgbw/set"):
        return topic.rsplit("/rgbw", 1)[0]
    if topic.endswith("/hvac_mode/set"):
        return topic.rsplit("/hvac_mode", 1)[0]
    if topic.endswith("/temperature/set"):
        return topic.rsplit("/temperature", 1)[0]
    if topic.endswith("/target_temperature/set"):
        return topic.rsplit("/target_temperature", 1)[0]
    if topic.endswith("/set"):
        return topic.rsplit("/set", 1)[0]
    return topic


def handle_command(client: mqtt.Client, topic: str, payload: str) -> None:
    value = payload.strip()
    base = command_base(topic)

    if topic.endswith("/brightness/set"):
        try:
            brightness = int(value)
            normalized = max(0, min(255, brightness))
            remember_last_brightness(base, normalized)
            publish_state(client, f"{base}/brightness/state", normalized)
            if normalized > 0:
                publish_state(client, f"{base}/state", "ON")
            else:
                publish_state(client, f"{base}/state", "OFF")
        except ValueError:
            pass
        return

    if topic.endswith("/color_temp/set"):
        try:
            temp = int(value)
            if temp <= 0:
                return
            normalized = max(2000, min(6500, temp))
            publish_state(client, f"{base}/color_temp/state", normalized)
            publish_state(client, f"{base}/state", "ON")
        except ValueError:
            pass
        return

    if topic.endswith("/rgb/set"):
        publish_state(client, f"{base}/rgb/state", value)
        publish_state(client, f"{base}/state", "ON")
        return

    if topic.endswith("/rgbw/set"):
        publish_state(client, f"{base}/rgbw/state", value)
        publish_state(client, f"{base}/state", "ON")
        return

    if topic.endswith("/hvac_mode/set"):
        publish_state(client, f"{base}/hvac_mode/state", value)
        return

    if topic.endswith("/temperature/set") or topic.endswith("/target_temperature/set"):
        try:
            temp = float(value)
            publish_state(client, f"{base}/temperature/state", temp)
            publish_state(client, f"{base}/current_temperature/state", temp)
            publish_state(client, f"{base}/target_temperature/state", temp)
            trigger_state_change(client, base, forced_state="HEAT")
            publish_state(client, f"{base}/hvac_mode/state", "off")
            publish_state(client, f"{base}/hvac_mode/state", "heat")
        except ValueError:
            pass
        return

    if topic.endswith("/set"):
        if value.upper() in {"ON", "OFF"}:
            publish_state(client, f"{base}/state", value.upper())
            if value.upper() == "OFF":
                publish_state(client, f"{base}/brightness/state", 0)
                publish_state(client, f"{base}/rgb/state", "0,0,0")
            elif value.upper() == "ON":
                remembered_brightness = remember_last_brightness(base, None)
                if remembered_brightness:
                    publish_state(client, f"{base}/brightness/state", remembered_brightness)
            return

        try:
            payload_json = json.loads(value)
        except json.JSONDecodeError:
            return

        if not isinstance(payload_json, dict):
            return

        state = payload_json.get("state")
        if isinstance(state, str):
            normalized_state = state.upper()
            publish_state(client, f"{base}/state", normalized_state)
            if normalized_state == "OFF":
                publish_state(client, f"{base}/brightness/state", 0)
                publish_state(client, f"{base}/rgb/state", "0,0,0")
            elif normalized_state == "ON":
                remembered_brightness = remember_last_brightness(base, None)
                if remembered_brightness:
                    publish_state(client, f"{base}/brightness/state", remembered_brightness)

        brightness = payload_json.get("brightness")
        if brightness is not None:
            try:
                brightness_value = int(brightness)
                normalized = max(0, min(255, brightness_value))
                remembered_brightness = remember_last_brightness(base, normalized)
                publish_state(client, f"{base}/brightness/state", normalized if normalized > 0 else remembered_brightness or 0)
                publish_state(client, f"{base}/state", "ON" if normalized > 0 else "OFF")
            except (TypeError, ValueError):
                pass

        color_temp = payload_json.get("color_temp")
        if color_temp is not None:
            try:
                temp = int(color_temp)
                if temp <= 0:
                    return
                publish_state(client, f"{base}/color_temp/state", max(2000, min(6500, temp)))
                publish_state(client, f"{base}/state", "ON")
                trigger_state_change(client, base)
            except (TypeError, ValueError):
                pass

        rgb_color = payload_json.get("rgb_color")
        if rgb_color is not None:
            try:
                rgb_values = ",".join(str(int(v)) for v in rgb_color)
                publish_state(client, f"{base}/rgb/state", rgb_values)
                publish_state(client, f"{base}/state", "ON")
            except (TypeError, ValueError):
                pass

        rgbw_color = payload_json.get("rgbw_color")
        if rgbw_color is not None:
            try:
                rgbw_values = ",".join(str(int(v)) for v in rgbw_color)
                publish_state(client, f"{base}/rgbw/state", rgbw_values)
                publish_state(client, f"{base}/state", "ON")
            except (TypeError, ValueError):
                pass

        return


def add_dimmer(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_dimmer_{idx:02d}"
    name = f"Mock Dimmer {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "light",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "brightness_state_topic": f"{base}/brightness/state",
            "brightness_command_topic": f"{base}/brightness/set",
            "brightness_scale": 255,
            "supported_color_modes": ["brightness"],
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_power_w",
        {
            "name": f"{name} Power",
            "unique_id": f"{uid}_power_w",
            "state_topic": f"{base}/power_w/state",
            "device_class": "power",
            "unit_of_measurement": "W",
            "state_class": "measurement",
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_energy_kwh",
        {
            "name": f"{name} Energy",
            "unique_id": f"{uid}_energy_kwh",
            "state_topic": f"{base}/energy_kwh/state",
            "device_class": "energy",
            "unit_of_measurement": "kWh",
            "state_class": "total_increasing",
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/brightness/state", 0)
    publish_state(client, f"{base}/power_w/state", 0)
    publish_state(client, f"{base}/energy_kwh/state", 0.0)


def add_relay(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_relay_{idx:02d}"
    name = f"Mock Relay {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "switch",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_power_w",
        {
            "name": f"{name} Power",
            "unique_id": f"{uid}_power_w",
            "state_topic": f"{base}/power_w/state",
            "device_class": "power",
            "unit_of_measurement": "W",
            "state_class": "measurement",
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_energy_kwh",
        {
            "name": f"{name} Energy",
            "unique_id": f"{uid}_energy_kwh",
            "state_topic": f"{base}/energy_kwh/state",
            "device_class": "energy",
            "unit_of_measurement": "kWh",
            "state_class": "total_increasing",
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/power_w/state", 0)
    publish_state(client, f"{base}/energy_kwh/state", 0.0)


def add_thermostat(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_thermostat_{idx:02d}"
    name = f"Mock Thermostat {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "climate",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "temperature_state_topic": f"{base}/temperature/state",
            "temperature_command_topic": f"{base}/temperature/set",
            "target_temperature_state_topic": f"{base}/target_temperature/state",
            "target_temperature_command_topic": f"{base}/target_temperature/set",
            "current_temperature_topic": f"{base}/current_temperature/state",
            "min_temp": 5,
            "max_temp": 30,
            "temp_step": 0.5,
            "precision": 0.5,
            "modes": ["heat", "off"],
            "mode_state_topic": f"{base}/hvac_mode/state",
            "mode_command_topic": f"{base}/hvac_mode/set",
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_power_w",
        {
            "name": f"{name} Power",
            "unique_id": f"{uid}_power_w",
            "state_topic": f"{base}/power_w/state",
            "device_class": "power",
            "unit_of_measurement": "W",
            "state_class": "measurement",
            "device": device_info(name, uid),
        },
    )

    publish_discovery(
        client,
        "sensor",
        f"{uid}_energy_kwh",
        {
            "name": f"{name} Energy",
            "unique_id": f"{uid}_energy_kwh",
            "state_topic": f"{base}/energy_kwh/state",
            "device_class": "energy",
            "unit_of_measurement": "kWh",
            "state_class": "total_increasing",
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/current_temperature/state", 21.0)
    publish_state(client, f"{base}/target_temperature/state", 21.5)
    publish_state(client, f"{base}/temperature/state", 21.5)
    publish_state(client, f"{base}/hvac_mode/state", "heat")
    publish_state(client, f"{base}/power_w/state", 0)
    publish_state(client, f"{base}/energy_kwh/state", 0.0)


def add_cct_light(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_cct_{idx:02d}"
    name = f"Mock CCT Light {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "light",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "brightness_state_topic": f"{base}/brightness/state",
            "brightness_command_topic": f"{base}/brightness/set",
            "brightness_scale": 255,
            "color_temp_state_topic": f"{base}/color_temp/state",
            "color_temp_command_topic": f"{base}/color_temp/set",
            # "min_temp_kelvin"/"max_temp_kelvin" are not real MQTT light config keys - HA
            # silently ignores unknown keys and falls back to native mireds (153..500) unless
            # `color_temp_kelvin: true` is set explicitly. The real keys are `min_kelvin`/
            # `max_kelvin` (see homeassistant/components/mqtt/const.py CONF_MIN_KELVIN/
            # CONF_MAX_KELVIN). Without this, color_temp round-trips through mireds instead of
            # Kelvin and comes back wildly wrong (e.g. asking for 3000K yields 500K).
            "color_temp_kelvin": True,
            "min_kelvin": 2000,
            "max_kelvin": 6500,
            "supported_color_modes": ["brightness", "color_temp"],
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/brightness/state", 0)
    publish_state(client, f"{base}/color_temp/state", 4000)


def add_rgb_light(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_rgb_{idx:02d}"
    name = f"Mock RGB Light {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "light",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "brightness_state_topic": f"{base}/brightness/state",
            "brightness_command_topic": f"{base}/brightness/set",
            "brightness_scale": 255,
            "rgb_state_topic": f"{base}/rgb/state",
            "rgb_command_topic": f"{base}/rgb/set",
            "supported_color_modes": ["brightness", "rgb"],
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/brightness/state", 0)
    publish_state(client, f"{base}/rgb/state", "255,255,255")


def add_rgbw_light(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_rgbw_{idx:02d}"
    name = f"Mock RGBW Light {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "light",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "brightness_state_topic": f"{base}/brightness/state",
            "brightness_command_topic": f"{base}/brightness/set",
            "brightness_scale": 255,
            "rgbw_state_topic": f"{base}/rgbw/state",
            "rgbw_command_topic": f"{base}/rgbw/set",
            "supported_color_modes": ["brightness", "rgbw"],
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/brightness/state", 0)
    publish_state(client, f"{base}/rgbw/state", "255,255,255,255")


def add_rgbcct_light(client: mqtt.Client, idx: int) -> None:
    uid = f"mock_rgbcct_{idx:02d}"
    name = f"Mock RGB+CCT Light {idx:02d}"
    base = f"namron/mock/{uid}"

    publish_discovery(
        client,
        "light",
        uid,
        {
            "name": name,
            "unique_id": uid,
            "state_topic": f"{base}/state",
            "command_topic": f"{base}/set",
            "brightness_state_topic": f"{base}/brightness/state",
            "brightness_command_topic": f"{base}/brightness/set",
            "brightness_scale": 255,
            "rgb_state_topic": f"{base}/rgb/state",
            "rgb_command_topic": f"{base}/rgb/set",
            "color_temp_state_topic": f"{base}/color_temp/state",
            "color_temp_command_topic": f"{base}/color_temp/set",
            # "min_temp_kelvin"/"max_temp_kelvin" are not real MQTT light config keys - HA
            # silently ignores unknown keys and falls back to native mireds (153..500) unless
            # `color_temp_kelvin: true` is set explicitly. The real keys are `min_kelvin`/
            # `max_kelvin` (see homeassistant/components/mqtt/const.py CONF_MIN_KELVIN/
            # CONF_MAX_KELVIN). Without this, color_temp round-trips through mireds instead of
            # Kelvin and comes back wildly wrong (e.g. asking for 3000K yields 500K).
            "color_temp_kelvin": True,
            "min_kelvin": 2000,
            "max_kelvin": 6500,
            "supported_color_modes": ["brightness", "rgb", "color_temp"],
            "device": device_info(name, uid),
        },
    )

    publish_state(client, f"{base}/state", "OFF")
    publish_state(client, f"{base}/brightness/state", 0)
    publish_state(client, f"{base}/rgb/state", "255,128,64")
    publish_state(client, f"{base}/color_temp/state", 4000)


def main() -> None:
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)

    def on_connect(_client: mqtt.Client, _userdata: Any, _flags: Any, _rc: int, _properties: Any = None) -> None:
        # Do not clear retained mock state on every reconnect: that replays empty retained payloads and
        # wipes the latest brightness/temperature values back to blank after the real publisher has already
        # written a fresh value. Manual cleanup is still available via reset_mock_broker_state().
        topics = [
            "namron/mock/+/set",
            "namron/mock/+/brightness/set",
            "namron/mock/+/color_temp/set",
            "namron/mock/+/rgb/set",
            "namron/mock/+/rgbw/set",
            "namron/mock/+/hvac_mode/set",
            "namron/mock/+/temperature/set",
            "namron/mock/+/target_temperature/set",
        ]
        _client.subscribe([(topic, 0) for topic in topics])

    def on_message(_client: mqtt.Client, _userdata: Any, msg: mqtt.MQTTMessage) -> None:
        topic = msg.topic
        payload = msg.payload.decode("utf-8", errors="replace")
        handle_command(_client, topic, payload)

    client.on_connect = on_connect
    client.on_message = on_message
    client.connect(BROKER_HOST, BROKER_PORT, 60)
    client.loop_start()

    # Startup should not wipe active state by publishing retained empty payloads. If a full cleanup is needed,
    # call reset_mock_broker_state() explicitly outside the live timer loop instead of doing it here.
    for idx in range(1, 5):
        add_dimmer(client, idx)
        add_relay(client, idx)
        add_thermostat(client, idx)
        add_cct_light(client, idx)

    add_rgb_light(client, 1)
    add_rgbw_light(client, 1)
    add_rgbcct_light(client, 1)

    try:
        client.loop_forever(retry_first_connection=True)
    finally:
        client.loop_stop()
        client.disconnect()


if __name__ == "__main__":
    main()
