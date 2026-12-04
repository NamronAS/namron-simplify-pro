"""Tester for Namron Zigbee Touch termostat 4512737/4512738."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, Thermostat
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_touch_thermostat_4512737.py"
_spec = importlib.util.spec_from_file_location("namron_touch_thermostat_4512737", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str = "4512737", manufacturer: str = "NAMRON AS"):
    """Signatur fra Homey-driverens endepunktliste (ikke lest fra enhet)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:50"), 0x1280)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301
    for cluster in (Thermostat, Metering, ElectricalMeasurement):
        ep.add_input_cluster(cluster.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def th():
    return DEVICE_REGISTRY.resolve(_make_device()).endpoints[1].thermostat


def _from_device(cluster, attr_id, value):
    # De private attributtene rapporteres med Sunricher-koden
    mfg = 0x1224 if attr_id in (0x1003, 0x100A, 0x2002) else None
    with cluster._quirk_attribute_update(attr_id, mfg):
        cluster._update_attribute(attr_id, value)


def _ok_request():
    return mock.AsyncMock(
        return_value=[[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
    )


@pytest.mark.parametrize("model", quirk.TOUCH_MODELS)
@pytest.mark.parametrize("manufacturer", quirk.NAMRON_MANUFACTURERS)
def test_quirk_applies(model, manufacturer):
    ep = DEVICE_REGISTRY.resolve(_make_device(model, manufacturer)).endpoints[1]
    assert isinstance(ep.thermostat, quirk.TouchThermostatCluster)
    assert isinstance(ep.smartenergy_metering, quirk.TouchMetering)


def test_heating_only(th):
    assert th.get("ctrl_sequence_of_oper") == ControlSequenceOfOperation.Heating_Only


def test_attribute_mapping(th):
    assert th.find_attribute("room_temperature").id == 0x0000
    assert th.find_attribute("floor_temperature").id == 0x0001
    assert th.find_attribute("home_setpoint").id == 0x0012
    assert th.find_attribute("local_temperature").id == quirk.VIRTUAL_TEMPERATURE_ID
    assert th.find_attribute("occupied_heating_setpoint").id == quirk.VIRTUAL_SETPOINT_ID
    for name in ("control_type", "hysteresis", "away"):
        attr = th.find_attribute(name)
        assert th._get_effective_manufacturer_code(attr) == 0x1224
    assert th._get_effective_manufacturer_code(th.find_attribute("home_setpoint")) is None


# --- Målt temperatur ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("control", "room", "floor", "expected"),
    [
        (quirk.TouchControlType.Rom, 2150, 2600, 2150),
        (quirk.TouchControlType.Gulv, 2150, 2600, 2600),
        (quirk.TouchControlType.Rom_og_gulv, 2150, 2600, 2150),
        (quirk.TouchControlType.Rom_og_gulv, 2700, 2600, 2600),
        (quirk.TouchControlType.Rom_og_gulv, 2150, -32768, 2150),  # ingen gulvføler
        (quirk.TouchControlType.Gulv, 2150, -32768, None),
        (None, 2150, 2600, 2150),
    ],
)
def test_measured_temperature(control, room, floor, expected):
    assert quirk.measured_temperature(control, room, floor) == expected


def test_local_temperature_follows_control_type(th):
    _from_device(th, 0x0000, 2100)
    _from_device(th, 0x0001, 2500)
    assert th.get("local_temperature") == 2100
    _from_device(th, 0x1003, quirk.TouchControlType.Gulv)
    assert th.get("local_temperature") == 2500
    _from_device(th, 0x0001, 2450)
    assert th.get("local_temperature") == 2450


@pytest.mark.parametrize(("raw", "expected"), [(2150, 21.5), (-32768, None), (None, None)])
def test_temperature_sensor_converter(raw, expected):
    assert quirk.temperature_celsius(raw) == expected


# --- Borte / settpunkt --------------------------------------------------------------


def test_setpoint_follows_away(th):
    _from_device(th, 0x0012, 2200)
    _from_device(th, 0x0014, 1600)
    assert th.get("occupied_heating_setpoint") == 2200
    _from_device(th, 0x2002, 1)
    assert th.get("occupied_heating_setpoint") == 1600
    _from_device(th, 0x2002, 0)
    assert th.get("occupied_heating_setpoint") == 2200


@pytest.mark.parametrize(("away", "target"), [(0, 0x0012), (1, 0x0014)])
def test_setpoint_write_goes_to_active_setpoint(th, away, target):
    _from_device(th, 0x2002, away)
    with mock.patch.object(th, "request", _ok_request()) as request:
        res = asyncio.run(th.write_attributes({"occupied_heating_setpoint": 1900}))
    assert res[0][0].status == foundation.Status.SUCCESS
    records = request.await_args.args[3]
    assert [(r.attrid, int(r.value.value)) for r in records] == [(target, 1900)]
    assert request.await_args.kwargs["manufacturer"] is None


def test_virtual_temperature_is_read_only(th):
    res = asyncio.run(th.write_attributes({"local_temperature": 2000}))
    assert res[0][0].status == foundation.Status.READ_ONLY


def test_read_virtual_reads_sources(th):
    read_ids = []

    async def fake_read(self, attrs, **kwargs):
        for a in attrs:
            attr_id = self.find_attribute(a).id
            read_ids.append(attr_id)
            value = {0x0000: 2000, 0x0001: 2300, 0x1003: 1}.get(attr_id)
            if value is not None:
                _from_device(self, attr_id, value)
        return {}, {}

    with mock.patch.object(quirk.CustomCluster, "read_attributes", fake_read):
        success, failure = asyncio.run(th.read_attributes(["local_temperature"]))
    assert success == {"local_temperature": 2300}
    assert failure == {}
    assert sorted(read_ids) == [0x0000, 0x0001, 0x1003]


@pytest.mark.parametrize(("value", "expected"), [(None, None), (0, False), (1, True), (2, False)])
def test_is_away(value, expected):
    assert quirk.is_away(value) is expected


# --- Rapportering / energi ----------------------------------------------------------


def test_reporting_for_virtual_goes_to_standard_sources(th):
    setpoint = th.find_attribute("occupied_heating_setpoint")
    cfg = mock.sentinel.cfg
    with mock.patch(
        "zigpy.zcl.Cluster.configure_reporting_multiple", mock.AsyncMock(return_value={})
    ) as parent:
        res = asyncio.run(th.configure_reporting_multiple({setpoint: cfg}))
    sent = {a.id for a in parent.await_args.args[-1]}
    assert sent == {0x0012, 0x0014}
    assert res[setpoint] == foundation.Status.SUCCESS


def test_energy_scale_is_fixed():
    metering = DEVICE_REGISTRY.resolve(_make_device()).endpoints[1].smartenergy_metering
    assert metering.get("divisor") == 10
    assert metering.get("multiplier") == 1


def test_entities():
    builder = quirk.namron_touch_thermostat
    keys = {m.translation_key for m in builder.entity_metadata}
    assert {
        "local_temperature",
        "room_temperature",
        "floor_temperature",
        "away_mode",
        "control_type",
        "hysteresis",
    } <= keys


def test_no_standard_switches_or_numbers():
    from zhaquirks.builder import EntityType

    for meta in quirk.namron_touch_thermostat.entity_metadata:
        if meta.entity_platform.value in ("switch", "number", "select", "button"):
            assert meta.entity_type != EntityType.STANDARD, meta.translation_key
