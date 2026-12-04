"""Tester for Namron Edge termostat (4512783/84, 4566702/03, T11_ZG)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, Identify, LevelControl, OnOff, Ota, Time
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, SystemMode, Thermostat, UserInterface
from zigpy.zcl.clusters.measurement import RelativeHumidity
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_hzc_thermostat.py"
_spec = importlib.util.spec_from_file_location("namron_hzc_thermostat", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str = "4512783", manufacturer: str = "Namron AS"):
    """Signatur fra Homey-driverens endepunktliste (ikke lest fra enhet)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:40"), 0x1270)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301
    for cluster in (
        Basic,
        Identify,
        OnOff,
        LevelControl,
        Time,
        Thermostat,
        UserInterface,
        RelativeHumidity,
        ElectricalMeasurement,
        Metering,
    ):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def device():
    return DEVICE_REGISTRY.resolve(_make_device())


def _th(device) -> quirk.EdgeThermostatCluster:
    return device.endpoints[1].thermostat


def _from_device(cluster, attr_id, value):
    with cluster._quirk_attribute_update(attr_id, None):
        cluster._update_attribute(attr_id, value)


def _ok_request():
    return mock.AsyncMock(
        return_value=[[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
    )


def _written(request_mock) -> list[tuple[int, int]]:
    out = []
    for call in request_mock.await_args_list:
        for record in call.args[3]:
            out.append((record.attrid, int(record.value.value)))
    return out


# --- Gjenkjenning -------------------------------------------------------------------


@pytest.mark.parametrize("model", quirk.EDGE_MODELS)
@pytest.mark.parametrize("manufacturer", quirk.EDGE_MANUFACTURERS)
def test_quirk_applies(model, manufacturer):
    dev = DEVICE_REGISTRY.resolve(_make_device(model, manufacturer))
    assert isinstance(dev.endpoints[1].thermostat, quirk.EdgeThermostatCluster)
    assert isinstance(dev.endpoints[1].on_off, quirk.EdgeOnOffCluster)


def test_does_not_steal_simplify_thermostat():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512795"))
    assert not isinstance(dev.endpoints[1].thermostat, quirk.EdgeThermostatCluster)


def test_heating_only(device):
    assert _th(device).get("ctrl_sequence_of_oper") == ControlSequenceOfOperation.Heating_Only


def test_attribute_mapping(device):
    th = _th(device)
    assert th.find_attribute("system_mode").id == quirk.VIRTUAL_SYSTEM_MODE_ID
    assert th.find_attribute("device_system_mode").id == 0x001C
    assert th.find_attribute("sensor_mode").id == 0x8004
    assert th.find_attribute("regulator_percentage").id == 0x801D
    assert th.find_attribute("window_open").is_manufacturer_specific is False


def test_hzc_attributes_written_without_manufacturer_code(device):
    th = _th(device)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"frost_protection": True}))
    assert request.await_args.kwargs["manufacturer"] is None


# --- Av/på via On/Off -------------------------------------------------------------


def test_on_off_drives_virtual_system_mode(device):
    th = _th(device)
    on_off = device.endpoints[1].on_off
    on_off._update_attribute(OnOff.AttributeDefs.on_off.id, t.Bool.true)
    assert th.get("system_mode") == SystemMode.Heat
    on_off._update_attribute(OnOff.AttributeDefs.on_off.id, t.Bool.false)
    assert th.get("system_mode") == SystemMode.Off


def test_write_system_mode_uses_on_off(device):
    th = _th(device)
    on_off = device.endpoints[1].on_off
    rsp = mock.MagicMock(status=foundation.Status.SUCCESS)
    with (
        mock.patch.object(on_off, "on", mock.AsyncMock(return_value=rsp)) as on,
        mock.patch.object(on_off, "off", mock.AsyncMock(return_value=rsp)) as off,
        mock.patch.object(th, "request", mock.AsyncMock()) as request,
    ):
        asyncio.run(th.write_attributes({"system_mode": SystemMode.Off}))
        off.assert_awaited_once()
        assert th.get("system_mode") == SystemMode.Off
        asyncio.run(th.write_attributes({"system_mode": SystemMode.Heat}))
        on.assert_awaited_once()
        request.assert_not_awaited()


def test_cool_rejected(device):
    res = asyncio.run(_th(device).write_attributes({"system_mode": SystemMode.Cool}))
    assert res[0][0].status == foundation.Status.INVALID_VALUE


# --- Styremodus / effektregulator ---------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0x00, quirk.EdgeControlMode.Termostat),
        (0x01, quirk.EdgeControlMode.Termostat),
        (0x06, quirk.EdgeControlMode.Effektregulator),
    ],
)
def test_sensor_mode_drives_control_mode(device, raw, expected):
    th = _th(device)
    _from_device(th, 0x8004, raw)
    assert th.get("control_mode") == expected


def test_control_mode_name_matches_gateway():
    """API Gateway (capabilities.py) sjekker state == «Effektregulator»."""
    assert quirk.EdgeControlMode.Effektregulator.name == "Effektregulator"


def test_switch_to_regulator_writes_sensor_mode_p(device):
    th = _th(device)
    with mock.patch.object(th, "request", _ok_request()) as request:
        res = asyncio.run(
            th.write_attributes({"control_mode": quirk.EdgeControlMode.Effektregulator})
        )
    assert res[0][0].status == foundation.Status.SUCCESS
    assert sorted(_written(request)) == [(0x8004, 6), (0x8007, 6)]
    assert th.get("control_mode") == quirk.EdgeControlMode.Effektregulator


def test_switch_back_restores_previous_sensor_mode(device):
    th = _th(device)
    _from_device(th, 0x8004, quirk.EdgeSensorMode.Gulv)
    _from_device(th, 0x8004, 0x06)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"control_mode": quirk.EdgeControlMode.Termostat}))
    assert sorted(_written(request)) == [(0x8004, 1), (0x8007, 0)]
    assert th.get("control_mode") == quirk.EdgeControlMode.Termostat


def test_switch_back_defaults_to_air(device):
    th = _th(device)
    _from_device(th, 0x8004, 0x06)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"control_mode": quirk.EdgeControlMode.Termostat}))
    assert (0x8004, 0) in _written(request)


def test_writing_sensor_mode_updates_control_mode(device):
    th = _th(device)
    _from_device(th, 0x8004, 0x06)
    with mock.patch.object(th, "request", _ok_request()):
        asyncio.run(th.write_attributes({"sensor_mode": quirk.EdgeSensorMode.Luft}))
    assert th.get("control_mode") == quirk.EdgeControlMode.Termostat


def test_read_control_mode_reads_sensor_mode(device):
    th = _th(device)

    async def fake_read(self, attrs, **kwargs):
        assert attrs == ["sensor_mode"]
        _from_device(self, 0x8004, 0x06)
        return {"sensor_mode": 6}, {}

    with mock.patch.object(quirk.CustomCluster, "read_attributes", fake_read):
        success, failure = asyncio.run(th.read_attributes(["control_mode"]))
    assert success == {"control_mode": quirk.EdgeControlMode.Effektregulator}
    assert failure == {}


# --- ECO ----------------------------------------------------------------------------


@pytest.mark.parametrize(("raw", "expected"), [(0x00, False), (0x04, True), (0x05, True), (0x01, False)])
def test_eco_from_programming_oper_mode(device, raw, expected):
    th = _th(device)
    _from_device(th, 0x0025, raw)
    assert bool(th.get("eco_mode")) is expected


def test_write_eco_sends_set_eco_command(device):
    th = _th(device)
    rsp = mock.MagicMock(status=foundation.Status.SUCCESS)
    with mock.patch.object(th, "request", mock.AsyncMock(return_value=rsp)) as request:
        res = asyncio.run(th.write_attributes({"eco_mode": True}))
    assert res[0][0].status == foundation.Status.SUCCESS
    call = request.await_args
    assert call.args[1] == 0x08  # kommando-ID
    assert call.kwargs["eco_mode"] is True
    assert call.kwargs["manufacturer"] is None
    assert th.get("eco_mode") == t.Bool.true


def test_eco_failure_reported(device):
    th = _th(device)
    rsp = mock.MagicMock(status=foundation.Status.FAILURE)
    with mock.patch.object(th, "request", mock.AsyncMock(return_value=rsp)):
        res = asyncio.run(th.write_attributes({"eco_mode": True}))
    assert res[0][0].status == foundation.Status.FAILURE


# --- Feil ---------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [(None, None), (0, False), (0x01, True), (0x80, True)])
def test_fault(value, expected):
    assert quirk.has_fault(value) is expected


# --- Tid ----------------------------------------------------------------------------


def test_device_time_request_triggers_sync(device):
    th = _th(device)
    with mock.patch.object(th, "create_catching_task") as task:
        _from_device(th, 0x800A, t.Bool.true)
    assert task.call_count == 1
    task.call_args.args[0].close()


def test_sync_time_writes_local_time(device):
    th = _th(device)

    async def run():
        with (
            mock.patch.object(th, "request", _ok_request()) as request,
            mock.patch.object(quirk, "local_timestamp", return_value=1_800_000_000),
        ):
            res = await th.write_attributes({"time_sync_trigger": 1})
            th._time_sync_handle.cancel()
        return res, request

    res, request = asyncio.run(run())
    assert res[0][0].status == foundation.Status.SUCCESS
    assert _written(request) == [(0x800B, 1_800_000_000)]


# --- Rapportering -------------------------------------------------------------------


def test_configure_reporting_maps_virtual_to_sources(device):
    th = _th(device)
    system_mode = th.find_attribute("system_mode")
    control_mode = th.find_attribute("control_mode")
    eco = th.find_attribute("eco_mode")
    sensor_mode = th.find_attribute("sensor_mode")
    oper = th.find_attribute("programing_oper_mode")
    cfg = mock.sentinel.cfg
    with mock.patch(
        "zigpy.zcl.Cluster.configure_reporting_multiple",
        mock.AsyncMock(return_value={}),
    ) as parent:
        res = asyncio.run(
            th.configure_reporting_multiple({system_mode: cfg, control_mode: cfg, eco: cfg})
        )
    assert parent.await_args.args[-1] == {sensor_mode: cfg, oper: cfg}
    assert set(res) == {system_mode, control_mode, eco}


# --- Entiteter ----------------------------------------------------------------------


def test_entities():
    builder = quirk.namron_edge_thermostat
    keys = {m.translation_key for m in builder.entity_metadata}
    assert {
        "namron_control_mode",
        "regulator_percentage",
        "eco_mode",
        "frost_protection",
        "local_temperature",
        "window_open",
        "fault",
        "sensor_mode",
        "namron_window_detection",
        "child_lock",
        "max_heat_temp",
        "active_backlight",
        "screen_on_time",
        "auto_time",
        "sync_time",
    } <= keys
    removed = {(f.cluster_id, f.unique_id_suffix) for f in builder.disabled_default_entities}
    assert (OnOff.cluster_id, None) in removed
    assert (LevelControl.cluster_id, None) in removed
    assert (UserInterface.cluster_id, "keypad_lockout") in removed


def test_max_heat_temp_is_tenths():
    meta = next(m for m in quirk.namron_edge_thermostat.entity_metadata if m.translation_key == "max_heat_temp")
    assert meta.multiplier == 0.1
    assert (meta.min, meta.max) == (15, 35)


def test_no_standard_switches_or_numbers():
    """Gatewayen ville ellers klassifisert termostaten som bryter (primary_entities)."""
    from zhaquirks.builder import EntityType

    for meta in quirk.namron_edge_thermostat.entity_metadata:
        if meta.entity_platform.value in ("switch", "number", "select", "button"):
            assert meta.entity_type != EntityType.STANDARD, meta.translation_key


# ======================================================================================
# T7E-ZG / T5-ZG (Zigbee termostat 16A, 4512758/59)
# ======================================================================================

from zigpy.zcl.clusters.hvac import RunningState  # noqa: E402


def _t7e_device(model: str = "4512758", manufacturer: str = "HZC"):
    """Signatur fra HZC sitt protokolldokument (cluster.md)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:41"), 0x1271)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301
    for cluster in (Basic, Identify, OnOff, Thermostat, UserInterface, ElectricalMeasurement, Metering):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Time.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def t7e():
    return DEVICE_REGISTRY.resolve(_t7e_device())


@pytest.mark.parametrize("model", quirk.T7E_MODELS)
@pytest.mark.parametrize("manufacturer", quirk.T7E_MANUFACTURERS)
def test_t7e_quirk_applies(model, manufacturer):
    dev = DEVICE_REGISTRY.resolve(_t7e_device(model, manufacturer))
    assert isinstance(dev.endpoints[1].thermostat, quirk.T7EThermostatCluster)
    assert isinstance(dev.endpoints[1].on_off, quirk.EdgeOnOffCluster)


def test_edge_is_not_t7e():
    dev = DEVICE_REGISTRY.resolve(_make_device())
    assert not isinstance(dev.endpoints[1].thermostat, quirk.T7EThermostatCluster)


def test_t7e_lacks_edge_only_attributes(t7e):
    th = _th(t7e)
    for attr_id in (0x800A, 0x800B, 0x801D, 0x8022, 0x8025, 0x8029):
        assert attr_id not in th.attributes
    assert th.find_attribute("backlight_switch").id == 0x8009
    with pytest.raises(KeyError):
        th.find_attribute("time_sync_trigger")


def test_t7e_on_off_drives_system_mode(t7e):
    th = _th(t7e)
    t7e.endpoints[1].on_off._update_attribute(OnOff.AttributeDefs.on_off.id, t.Bool.true)
    assert th.get("system_mode") == SystemMode.Heat


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0x04, RunningState.Heat_State_On), (0x10, RunningState.Idle), (0x00, RunningState.Idle)],
)
def test_t7e_running_mode_drives_running_state(t7e, raw, expected):
    th = _th(t7e)
    _from_device(th, 0x001E, raw)
    assert th.get("running_state") == expected


def test_t7e_running_state_reporting_goes_to_running_mode(t7e):
    th = _th(t7e)
    running_state = th.find_attribute("running_state")
    running_mode = th.find_attribute("running_mode")
    cfg = mock.sentinel.cfg
    with mock.patch(
        "zigpy.zcl.Cluster.configure_reporting_multiple", mock.AsyncMock(return_value={})
    ) as parent:
        res = asyncio.run(th.configure_reporting_multiple({running_state: cfg}))
    assert parent.await_args.args[-1] == {running_mode: cfg}
    assert res[running_state] == foundation.Status.SUCCESS


def test_t7e_regulator_uses_last_minutes(t7e):
    th = _th(t7e)
    _from_device(th, 0x8007, 12)
    _from_device(th, 0x8004, quirk.T7ESensorMode.Gulv)
    # Til termostat: minutter nullstilles, men huskes
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"control_mode": quirk.EdgeControlMode.Termostat}))
    assert sorted(_written(request)) == [(0x8004, 1), (0x8007, 0)]
    # Til regulator: P og de huskede minuttene
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"control_mode": quirk.EdgeControlMode.Effektregulator}))
    assert sorted(_written(request)) == [(0x8004, 6), (0x8007, 12)]


def test_t7e_regulator_defaults_to_30_minutes(t7e):
    th = _th(t7e)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"control_mode": quirk.EdgeControlMode.Effektregulator}))
    assert (0x8007, 30) in _written(request)


def test_t7e_device_time_request_is_ignored(t7e):
    th = _th(t7e)
    with mock.patch.object(th, "create_catching_task") as task:
        _from_device(th, 0x8022, t.Bool.true)  # ukjent attributt på T7E
    task.assert_not_called()


def test_t7e_entities():
    builder = quirk.namron_t7e_thermostat
    keys = {m.translation_key for m in builder.entity_metadata}
    assert {
        "namron_control_mode",
        "eco_mode",
        "frost_protection",
        "window_open",
        "fault",
        "sensor_mode",
        "child_lock",
        "regulator_minutes",
        "idle_backlight",
        "backlight_switch",
    } <= keys
    # Ikke på T7E
    assert not keys & {"auto_time", "sync_time", "max_heat_temp", "screen_on_time"}
    # Skrivbart nivå finnes ikke - nivået er ZHA sin PI Heating Demand-sensor
    assert "regulator_percentage" not in keys
    changed = {
        m.filter.unique_id_suffix: m.new_translation_key
        for m in builder.changed_entity_metadata
    }
    assert changed["pi_heating_demand"] == "regulator_percentage"


def test_t7e_no_standard_switches_or_numbers():
    from zhaquirks.builder import EntityType

    for meta in quirk.namron_t7e_thermostat.entity_metadata:
        if meta.entity_platform.value in ("switch", "number", "select", "button"):
            assert meta.entity_type != EntityType.STANDARD, meta.translation_key
