"""Tester for Namron BeTouch termostat 4512752/53 (Tuya TS0601)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.hvac import RunningState, Thermostat

from zha.quirks import DEVICE_REGISTRY
from zhaquirks.tuya import TuyaData, TuyaDatapointData
from zhaquirks.tuya.mcu import TuyaClusterData

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_tuya_thermostat_4512752.py"
_spec = importlib.util.spec_from_file_location("namron_tuya_thermostat_4512752", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(manufacturer: str = "_TZE200_meax51yr"):
    """Signatur fra Homey-intervjuene (endepunkt 1: 0, 10, 513, 61184)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:52"), 0x1252)
    dev.manufacturer = manufacturer
    dev.model = "TS0601"
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0051
    for cluster_id in (0x0000, 0x000A, 0x0201, 0xEF00):
        ep.add_input_cluster(cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def ep():
    return DEVICE_REGISTRY.resolve(_make_device()).endpoints[1]


def _dp(ep, dp: int, value):
    ep.tuya_manufacturer._dp_2_attr_update(TuyaDatapointData(dp=dp, data=TuyaData(value)))


def _to_dp(ep, attr: str, value):
    data = TuyaClusterData(
        endpoint_id=1,
        cluster_name="thermostat",
        cluster_attr=attr,
        attr_value=value,
        expect_reply=False,
        manufacturer=None,
    )
    (command,) = ep.tuya_manufacturer.from_cluster_data(data)
    (record,) = command.datapoints
    return record.dp, record.data.payload


@pytest.mark.parametrize("manufacturer", quirk.TUYA_MANUFACTURERS)
def test_quirk_applies_and_wins_over_upstream(manufacturer):
    ep = DEVICE_REGISTRY.resolve(_make_device(manufacturer)).endpoints[1]
    assert isinstance(ep.thermostat, quirk.NamronTuyaThermostat)


def test_setpoint_limits(ep):
    th = ep.thermostat
    assert th.get("min_heat_setpoint_limit") == 500
    assert th.get("max_heat_setpoint_limit") == 3500


def test_dp107_is_not_setpoint_limit(ep):
    _dp(ep, 107, t.int32s(95))
    assert ep.thermostat.get("max_heat_setpoint_limit") == 3500


# --- Temperatur ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"), [(21, 2100), (0, 0), (1000, None), (0x8000, None), (0xFFFF, None)]
)
def test_temperature_from_dp(raw, expected):
    assert quirk.temperature_from_dp(raw) == expected


def test_local_temperature_follows_sensor_type(ep):
    th = ep.thermostat
    _dp(ep, 24, t.int32s(21))
    _dp(ep, 101, t.int32s(26))
    assert th.get("local_temperature") == 2100
    _dp(ep, 102, quirk.TuyaSensorType.Gulv)
    assert th.get("local_temperature") == 2600
    _dp(ep, 101, t.int32s(27))
    assert th.get("local_temperature") == 2700
    _dp(ep, 102, quirk.TuyaSensorType.Rom_og_gulv)
    assert th.get("local_temperature") == 2100
    assert th.get("air_temperature") == 2100
    assert th.get("floor_temperature") == 2700


def test_disconnected_floor_sensor(ep):
    _dp(ep, 102, quirk.TuyaSensorType.Gulv)
    _dp(ep, 101, t.int32s(1000))
    assert ep.thermostat.get("local_temperature") is None


# --- Settpunkt / av-på ---------------------------------------------------------------


def test_setpoint_from_dp(ep):
    _dp(ep, 16, t.int32s(22))
    assert ep.thermostat.get("occupied_heating_setpoint") == 2200


@pytest.mark.parametrize(("value", "expected"), [(2150, 22), (2140, 21), (400, 5), (4000, 35)])
def test_setpoint_to_dp(ep, value, expected):
    dp, payload = _to_dp(ep, "occupied_heating_setpoint", value)
    assert (dp, payload) == (16, expected)


def test_system_mode(ep):
    _dp(ep, 1, t.Bool(True))
    assert ep.thermostat.get("system_mode") == Thermostat.SystemMode.Heat
    _dp(ep, 1, t.Bool(False))
    assert ep.thermostat.get("system_mode") == Thermostat.SystemMode.Off
    assert _to_dp(ep, "system_mode", Thermostat.SystemMode.Heat) == (1, True)


def test_running_state(ep):
    _dp(ep, 104, t.Bool(True))
    assert ep.thermostat.get("running_state") == RunningState.Heat_State_On
    _dp(ep, 104, t.Bool(False))
    assert ep.thermostat.get("running_state") == RunningState.Idle


# --- Modus / regulator ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0, quirk.TuyaWorkMode.Manuell), (2, quirk.TuyaWorkMode.Borte), (3, quirk.TuyaWorkMode.Manuell)],
)
def test_work_mode(ep, raw, expected):
    _dp(ep, 2, t.enum8(raw))
    assert ep.thermostat.get("work_mode") == expected


def test_control_mode_names_match_gateway(ep):
    _dp(ep, 108, quirk.TuyaControlMode(0))
    assert ep.thermostat.get("control_mode").name == "Effektregulator"
    assert _to_dp(ep, "control_mode", quirk.TuyaControlMode.Termostat) == (108, 1)


def test_regulator_level_and_period(ep):
    _dp(ep, 110, t.int32s(45))
    assert ep.thermostat.get("regulator_percentage") == 45
    assert _to_dp(ep, "regulator_percentage", 60) == (110, 60)
    _dp(ep, 109, quirk.TuyaRegulatorPeriod(3))
    assert ep.thermostat.get("regulator_period") == quirk.TuyaRegulatorPeriod._120_min


def test_large_power_and_energy(ep):
    _dp(ep, 122, t.int32s(3500))
    _dp(ep, 123, t.int32s(123456))
    mcu = ep.tuya_manufacturer
    assert mcu.get("power") == 3500
    assert mcu.get("energy") == 123456


# --- Entiteter -----------------------------------------------------------------------


def test_entities():
    keys = {m.translation_key for m in quirk.namron_tuya_thermostat.entity_metadata}
    assert {
        "work_mode",
        "namron_control_mode",
        "regulator_percentage",
        "regulator_period",
        "sensor_mode",
        "room_temperature",
        "floor_temperature",
        "child_lock",
        "namron_summation_delivered",
    } <= keys


def test_no_standard_switches_or_numbers():
    from zhaquirks.builder import EntityType

    for meta in quirk.namron_tuya_thermostat.entity_metadata:
        if meta.translation_key == "work_mode":
            continue  # som T500: vanlig select, vises som modusvalg i appen
        if meta.entity_platform.value in ("switch", "number", "select", "button"):
            assert meta.entity_type != EntityType.STANDARD, meta.translation_key
