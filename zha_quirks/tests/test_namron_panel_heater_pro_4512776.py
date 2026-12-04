"""Tester for Namron Panel Heater PRO 4512776/4512777 (modell «Panel Heater»)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, Groups, Identify, Ota, Time
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, Thermostat, UserInterface
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_panel_heater_pro_4512776.py"
_spec = importlib.util.spec_from_file_location("namron_panel_heater_pro_4512776", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str = "Panel Heater", manufacturer: str = "NAMRON AS"):
    """Signatur fra Homey-driverens endepunktliste (ikke lest fra enhet)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:30"), 0x1260)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301
    for cluster in (Basic, Identify, Groups, Time, Thermostat, UserInterface, Metering, ElectricalMeasurement):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


def _ep():
    return DEVICE_REGISTRY.resolve(_make_device()).endpoints[1]


@pytest.mark.parametrize("manufacturer", quirk.NAMRON_MANUFACTURERS)
def test_quirk_applies(manufacturer):
    assert type(DEVICE_REGISTRY.resolve(_make_device(manufacturer=manufacturer))) is not zigpy.device.Device


def test_quirk_does_not_apply_to_540139x():
    dev = DEVICE_REGISTRY.resolve(_make_device("5401394"))
    assert not isinstance(dev.endpoints[1].thermostat, quirk.NamronPanelHeaterProThermostat)


def test_clusters_replaced():
    ep = _ep()
    assert isinstance(ep.thermostat, quirk.NamronPanelHeaterProThermostat)
    assert isinstance(ep.thermostat_ui, quirk.NamronPanelHeaterProUserInterface)
    assert isinstance(ep.smartenergy_metering, quirk.NamronPanelHeaterProMetering)
    assert type(ep.electrical_measurement) is ElectricalMeasurement


def test_setpoint_range_is_constant_5_to_35():
    th = _ep().thermostat
    assert th.get("abs_min_heat_setpoint_limit") == 500
    assert th.get("abs_max_heat_setpoint_limit") == 3500
    assert th.get("ctrl_sequence_of_oper") == ControlSequenceOfOperation.Heating_Only


def test_metering_scale_is_fixed():
    metering = _ep().smartenergy_metering
    assert metering.get("divisor") == 10
    assert metering.get("multiplier") == 1
    with mock.patch.object(metering, "_read_attributes", new=mock.AsyncMock()) as read:
        success, _ = asyncio.run(metering.read_attributes(["divisor", "multiplier"]))
    read.assert_not_called()
    assert success == {"divisor": 10, "multiplier": 1}


@pytest.mark.parametrize(
    ("name", "attr_id"),
    [
        ("display_auto_off", 0x1001),
        ("power_up_status", 0x1004),
        ("window_open_check", 0x1009),
        ("hysteresis", 0x100A),
        ("window_open", 0x100B),
        ("adaptive_function", 0x100C),
        ("internal_overheat", 0x2002),
        ("pid_kp", 0x2006),
        ("pid_kd", 0x2007),
        ("pid_ki", 0x2008),
        ("control_method", 0x2009),
    ],
)
def test_private_attributes_use_sunricher_code(name, attr_id):
    attr = getattr(quirk.NamronPanelHeaterProThermostat.AttributeDefs, name)
    assert attr.id == attr_id
    assert _ep().thermostat._get_effective_manufacturer_code(attr) == 0x1224


def test_wire_types():
    defs = quirk.NamronPanelHeaterProThermostat.AttributeDefs
    for name in ("display_auto_off", "window_open_check", "window_open", "adaptive_function"):
        assert getattr(defs, name).zcl_type == foundation.DataTypeId.enum8
    for name in ("pid_kp", "pid_ki", "pid_kd"):
        assert getattr(defs, name).zcl_type == foundation.DataTypeId.uint16


def _meta(key):
    return next(m for m in quirk.namron_panel_heater_pro.entity_metadata if m.translation_key == key)


@pytest.mark.parametrize("key", ["namron_window_detection", "adaptive_heating"])
def test_pro_switches_are_inverted(key):
    meta = _meta(key)
    assert (meta.on_value, meta.off_value) == (0, 1)


def test_display_auto_off_is_not_inverted():
    meta = _meta("display_auto_off")
    assert (meta.on_value, meta.off_value) == (1, 0)


@pytest.mark.parametrize("key", ["pid_kp", "pid_ki", "pid_kd"])
def test_pid_parameters_hidden_and_scaled(key):
    meta = _meta(key)
    assert meta.initially_disabled
    assert meta.multiplier == 0.001
    assert (meta.min, meta.max) == (0, 1)


def test_entities_and_removed_defaults():
    builder = quirk.namron_panel_heater_pro
    keys = {m.translation_key for m in builder.entity_metadata}
    assert {
        "local_temperature",
        "window_open",
        "overheat",
        "child_lock",
        "namron_window_detection",
        "adaptive_heating",
        "control_method",
        "hysteresis",
        "power_up_status",
        "display_auto_off",
    } <= keys
    removed = {f.unique_id_suffix for f in builder.disabled_default_entities}
    assert removed >= {"min_heat_setpoint_limit", "max_heat_setpoint_limit", "keypad_lockout"}


@pytest.mark.parametrize(("value", "expected"), [(None, None), (0, False), (1, True), (2, True)])
def test_overheat_alarm(value, expected):
    if value is not None:
        value = quirk.NamronOverheat(value)
    assert quirk.is_overheated(value) is expected
