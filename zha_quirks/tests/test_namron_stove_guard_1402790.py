"""Tester for Namron Zigbee komfyrvakt 1402790."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, Identify, OnOff, PowerConfiguration
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.measurement import TemperatureMeasurement
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_stove_guard_1402790.py"
_spec = importlib.util.spec_from_file_location("namron_stove_guard_1402790", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)

MEASURED = TemperatureMeasurement.AttributeDefs.measured_value.id


def _make_device(model: str = "1402790", manufacturer: str = "NAMRON AS"):
    """Signatur fra Interview2025.json i Homey-driveren."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("f4:ce:36:20:0f:a7:fe:a0"), 0x7DD3)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0051
    for cluster in (
        Basic, Identify, OnOff, Metering, ElectricalMeasurement,
        PowerConfiguration, TemperatureMeasurement,
    ):
        ep.add_input_cluster(cluster.cluster_id)
    ep2 = dev.add_endpoint(2)
    ep2.profile_id = 0x0104
    ep2.device_type = 0x0002
    for cluster_id in (0x0000, 0x0003, 0x0006, 0x0005, 0x0004):
        ep2.add_input_cluster(cluster_id)
    for e in (ep, ep2):
        e.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def dev():
    return DEVICE_REGISTRY.resolve(_make_device())


@pytest.fixture
def temp(dev):
    return dev.endpoints[1].temperature


@pytest.mark.parametrize("model", quirk.STOVE_GUARD_MODELS)
@pytest.mark.parametrize("manufacturer", quirk.STOVE_GUARD_MANUFACTURERS)
def test_quirk_applies(model, manufacturer):
    ep = DEVICE_REGISTRY.resolve(_make_device(model, manufacturer)).endpoints[1]
    assert isinstance(ep.on_off, quirk.StoveGuardOnOff)
    assert isinstance(ep.temperature, quirk.StoveGuardTemperature)
    assert isinstance(ep.electrical_measurement, quirk.StoveGuardElectricalMeasurement)


def test_endpoint_2_is_untouched(dev):
    assert not isinstance(dev.endpoints[2].on_off, quirk.StoveGuardOnOff)


# --- Av/på -------------------------------------------------------------------------


@pytest.mark.parametrize("command", ["on", "toggle", "on_with_timed_off"])
def test_on_is_rejected(dev, command):
    on_off = dev.endpoints[1].on_off
    with mock.patch.object(on_off, "request", mock.AsyncMock()) as request:
        kwargs = (
            {"on_off_control": 0, "on_time": 10, "off_wait_time": 0}
            if command == "on_with_timed_off"
            else {}
        )
        result = asyncio.run(getattr(on_off, command)(**kwargs))
    assert result[1] == foundation.Status.NOT_AUTHORIZED
    request.assert_not_called()


def test_off_is_sent(dev):
    on_off = dev.endpoints[1].on_off
    ok = [OnOff.ServerCommandDefs.off.id, foundation.Status.SUCCESS]
    with mock.patch.object(on_off, "request", mock.AsyncMock(return_value=ok)) as request:
        result = asyncio.run(on_off.off())
    assert result[1] == foundation.Status.SUCCESS
    request.assert_awaited_once()


# --- Temperatur ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(2150, 22), (2149, 21), (5000, 50), (-32768, None), (None, None), (-250, -2)],
)
def test_whole_degrees(raw, expected):
    assert quirk.temperature_whole_degrees(raw) == expected


def test_invalid_temperature_is_unknown(temp):
    temp._update_attribute(MEASURED, -32768)
    assert temp.get("measured_value") is None


def test_scaling_constants(dev):
    em = dev.endpoints[1].electrical_measurement
    assert em.get("ac_power_divisor") == 1
    assert em.get("ac_power_multiplier") == 1


# --- Tørrkoking ----------------------------------------------------------------------


def test_defaults(temp):
    assert temp.get("dry_cooking_temp_threshold") == 50
    assert temp.get("dry_cooking_time_threshold") == 30
    assert bool(temp.get("dry_cooking")) is False


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    c = _Clock()
    with mock.patch.object(quirk.time, "monotonic", c):
        yield c


def test_alarm_after_time_threshold(temp, clock):
    temp._update_attribute(MEASURED, 5500)
    assert temp._dry_start == 1000.0
    assert bool(temp.get("dry_cooking")) is False

    clock.now += 29 * 60
    temp._update_attribute(MEASURED, 6000)
    assert bool(temp.get("dry_cooking")) is False

    clock.now += 60
    temp._update_attribute(MEASURED, 6000)
    assert bool(temp.get("dry_cooking")) is True


def test_drop_below_threshold_resets(temp, clock):
    temp._update_attribute(MEASURED, 5500)
    clock.now += 31 * 60
    temp._update_attribute(MEASURED, 5500)
    assert bool(temp.get("dry_cooking")) is True

    temp._update_attribute(MEASURED, 4900)  # 49 °C < 50
    assert bool(temp.get("dry_cooking")) is False
    assert temp._dry_start is None


def test_rounding_at_threshold(temp, clock):
    temp._update_attribute(MEASURED, 4950)  # 49,5 -> 50 (Math.round)
    assert temp._dry_start is not None
    temp._update_attribute(MEASURED, 4949)
    assert temp._dry_start is None


def test_invalid_temperature_clears_timer(temp, clock):
    temp._update_attribute(MEASURED, 6000)
    temp._update_attribute(MEASURED, -32768)
    assert temp._dry_start is None


def test_threshold_change_reevaluates(temp, clock):
    temp._update_attribute(MEASURED, 6000)
    assert temp._dry_start is not None
    asyncio.run(temp.write_attributes({"dry_cooking_temp_threshold": 70}))
    assert temp._dry_start is None
    asyncio.run(temp.write_attributes({"dry_cooking_temp_threshold": 55}))
    assert temp._dry_start is not None


def test_time_threshold_used(temp, clock):
    asyncio.run(temp.write_attributes({"dry_cooking_time_threshold": 60}))
    temp._update_attribute(MEASURED, 6000)
    clock.now += 45 * 60
    temp._update_attribute(MEASURED, 6000)
    assert bool(temp.get("dry_cooking")) is False
    clock.now += 15 * 60
    temp._update_attribute(MEASURED, 6000)
    assert bool(temp.get("dry_cooking")) is True


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("dry_cooking_temp_threshold", 200, 150),
        ("dry_cooking_temp_threshold", 10, 45),
        ("dry_cooking_time_threshold", 5, 30),
        ("dry_cooking_time_threshold", 90, 90),
    ],
)
def test_write_settings_is_local_and_clamped(temp, name, value, expected):
    with mock.patch.object(temp, "request", mock.AsyncMock()) as request:
        res = asyncio.run(temp.write_attributes({name: value}))
    assert res[0][0].status == foundation.Status.SUCCESS
    assert temp.get(name) == expected
    request.assert_not_called()


def test_alarm_is_read_only(temp):
    res = asyncio.run(temp.write_attributes({"dry_cooking": True}))
    assert res[0][0].status == foundation.Status.READ_ONLY


def test_read_virtual_is_local(temp):
    with mock.patch.object(temp, "request", mock.AsyncMock()) as request:
        success, failure = asyncio.run(
            temp.read_attributes(["dry_cooking_temp_threshold", "dry_cooking"])
        )
    assert success == {"dry_cooking_temp_threshold": 50, "dry_cooking": False}
    assert failure == {}
    request.assert_not_called()


def test_timer_fires_in_loop(dev, clock):
    """Med en kjørende løkke settes alarmen av call_later, uten ny måling."""

    async def scenario():
        temp = dev.endpoints[1].temperature
        with mock.patch.object(temp, "_read_temperature", mock.AsyncMock()):
            temp._update_attribute(MEASURED, 6000)
            assert temp._dry_handle is not None
            clock.now += 30 * 60
            temp._dry_handle._callback()
            assert bool(temp.get("dry_cooking")) is True
            temp._clear_dry_cooking()
            if temp._poll_handle:
                temp._poll_handle.cancel()

    asyncio.run(scenario())


# --- Entiteter -----------------------------------------------------------------------


def test_entities():
    builder = quirk.namron_stove_guard
    keys = {m.translation_key for m in builder.entity_metadata}
    assert {"dry_cooking", "dry_cooking_temp_threshold", "dry_cooking_time_threshold"} <= keys
    hidden = {(f.endpoint_id, f.cluster_id) for f in builder.disabled_default_entities}
    assert (2, OnOff.cluster_id) in hidden


def test_no_standard_numbers():
    from zhaquirks.builder import EntityType

    for meta in quirk.namron_stove_guard.entity_metadata:
        if meta.entity_platform.value in ("switch", "number", "select", "button"):
            assert meta.entity_type != EntityType.STANDARD, meta.translation_key
