"""Tester for Namron Zigbee panelovn 5401392-5401399."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Alarms, Basic, Groups, Identify, Ota, Scenes, Time
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, Thermostat, UserInterface
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_panel_heater_540139x.py"
_spec = importlib.util.spec_from_file_location("namron_panel_heater_540139x", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)

ALL_MODELS = [model for model, _watt in quirk.PANEL_HEATER_MODELS]


def _make_device(model: str, manufacturer: str = "NAMRON AS") -> zigpy.device.Device:
    """Signatur fra Homey-interview av 5401398."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:20"), 0x1250)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301  # Thermostat
    for cluster in (
        Basic,
        Identify,
        Groups,
        Scenes,
        Alarms,
        Time,
        Thermostat,
        UserInterface,
        Metering,
        ElectricalMeasurement,
    ):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


def _thermostat(model: str = "5401398"):
    return DEVICE_REGISTRY.resolve(_make_device(model)).endpoints[1].thermostat


@pytest.mark.parametrize("model", ALL_MODELS)
def test_quirk_applies_to_all_models(model):
    dev = DEVICE_REGISTRY.resolve(_make_device(model))
    assert type(dev) is not zigpy.device.Device


@pytest.mark.parametrize("manufacturer", quirk.NAMRON_MANUFACTURERS)
def test_quirk_applies_to_all_manufacturer_spellings(manufacturer):
    dev = DEVICE_REGISTRY.resolve(_make_device("5401394", manufacturer))
    assert type(dev) is not zigpy.device.Device


def test_quirk_does_not_apply_to_other_models():
    assert type(DEVICE_REGISTRY.resolve(_make_device("5401391"))) is zigpy.device.Device


def test_clusters_replaced():
    ep = DEVICE_REGISTRY.resolve(_make_device("5401392")).endpoints[1]
    assert isinstance(ep.thermostat, quirk.NamronPanelHeaterThermostat)
    assert isinstance(ep.thermostat_ui, quirk.NamronPanelHeaterUserInterface)
    assert type(ep.smartenergy_metering) is Metering
    assert type(ep.electrical_measurement) is ElectricalMeasurement


def test_setpoint_range_is_constant_5_to_35():
    th = _thermostat()
    assert th.get("abs_min_heat_setpoint_limit") == 500
    assert th.get("abs_max_heat_setpoint_limit") == 3500
    assert th.get("ctrl_sequence_of_oper") == ControlSequenceOfOperation.Heating_Only
    assert not th.is_attribute_unsupported("abs_min_heat_setpoint_limit")


def test_constant_limits_are_not_read_from_device():
    th = _thermostat()
    with mock.patch.object(th, "_read_attributes", new=mock.AsyncMock()) as read:
        success, failure = asyncio.run(
            th.read_attributes(["abs_min_heat_setpoint_limit", "abs_max_heat_setpoint_limit"])
        )
    read.assert_not_called()
    assert success == {
        "abs_min_heat_setpoint_limit": 500,
        "abs_max_heat_setpoint_limit": 3500,
    }
    assert failure == {}


@pytest.mark.parametrize(
    ("name", "attr_id"),
    [
        ("display_brightness", 0x1000),
        ("display_auto_off", 0x1001),
        ("power_up_status", 0x1004),
        ("window_open_check", 0x1009),
        ("hysteresis", 0x100A),
        ("window_open", 0x100B),
        ("internal_overheat", 0x2002),
    ],
)
def test_private_attributes_use_sunricher_code(name, attr_id):
    attr = getattr(quirk.NamronPanelHeaterThermostat.AttributeDefs, name)
    assert attr.id == attr_id
    assert attr.manufacturer_code == 0x1224
    th = _thermostat()
    assert th._get_effective_manufacturer_code(attr) == 0x1224


def test_enum_like_attributes_keep_enum8_on_air():
    defs = quirk.NamronPanelHeaterThermostat.AttributeDefs
    for name in ("display_brightness", "display_auto_off", "window_open_check", "window_open"):
        assert getattr(defs, name).zcl_type == foundation.DataTypeId.enum8
    assert defs.hysteresis.zcl_type == foundation.DataTypeId.uint8


def test_standard_attributes_are_not_manufacturer_specific():
    th = _thermostat()
    attr = Thermostat.AttributeDefs.occupied_heating_setpoint
    assert th._get_effective_manufacturer_code(attr) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), (0, False), (1, True), (2, True)],
)
def test_overheat_alarm(value, expected):
    if value is not None:
        value = quirk.NamronOverheat(value)
    assert quirk.is_overheated(value) is expected


def _entities():
    return quirk.namron_panel_heater


def test_entities_and_removed_defaults():
    entry = _entities()
    keys = {m.translation_key for m in entry.entity_metadata}
    assert {
        "local_temperature",
        "window_open",
        "overheat",
        "child_lock",
        "namron_window_detection",
        "hysteresis",
        "power_up_status",
        "display_brightness",
        "display_auto_off",
    } <= keys
    removed = {f.unique_id_suffix for f in entry.disabled_default_entities if hasattr(f, "unique_id_suffix")}
    assert removed >= {
        "min_heat_setpoint_limit",
        "max_heat_setpoint_limit",
        "pi_heating_demand",
        "setpoint_change_source",
        "setpoint_change_source_timestamp",
        "keypad_lockout",
    }


def test_hysteresis_scaling():
    entry = _entities()
    hyst = next(m for m in entry.entity_metadata if m.translation_key == "hysteresis")
    assert hyst.multiplier == 0.1
    assert (hyst.min, hyst.max, hyst.step) == (0.5, 5.0, 0.1)
