"""Tester for Namron Simplify Termostat 16A (4512795 / 4512796)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, Identify, OnOff, Ota
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.hvac import (
    ControlSequenceOfOperation,
    RunningState,
    SystemMode,
    Thermostat,
    UserInterface,
)
from zigpy.zcl.clusters.measurement import RelativeHumidity
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_thermostat_4512795.py"
_spec = importlib.util.spec_from_file_location("namron_thermostat_4512795", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str) -> zigpy.device.Device:
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:01"), 0x1234)
    dev.manufacturer = "Namron AS"
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0301
    for cluster in (
        Basic,
        Identify,
        OnOff,
        Thermostat,
        UserInterface,
        RelativeHumidity,
        Metering,
        ElectricalMeasurement,
    ):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.add_output_cluster(Identify.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture(params=["4512795", "4512796"])
def device(request):
    return DEVICE_REGISTRY.resolve(_make_device(request.param))


def _thermostat(device) -> quirk.NamronThermostatCluster:
    return device.endpoints[1].thermostat


def _report(cluster, attr_id: int, value, *, manufacturer=None) -> None:
    attr_def = cluster.find_attribute(attr_id, manufacturer_code=manufacturer)
    data_type = foundation.DataType.from_python_type(attr_def.type).type_id
    hdr = foundation.ZCLHeader.general(
        tsn=1,
        command_id=foundation.GeneralCommand.Report_Attributes,
        manufacturer=manufacturer,
    )
    args = foundation.GENERAL_COMMANDS[
        foundation.GeneralCommand.Report_Attributes
    ].schema(
        attribute_reports=[
            foundation.Attribute(
                attr_id, foundation.TypeValue(type=data_type, value=value)
            )
        ]
    )
    async def _handle() -> None:
        # zigpy sender default response som en task, så vi trenger en løkke
        with mock.patch.object(cluster, "reply", mock.AsyncMock()):
            cluster.handle_cluster_general_request(hdr, args)
            await asyncio.sleep(0)

    asyncio.run(_handle())


def test_quirk_applies_to_both_colours(device):
    th = _thermostat(device)
    assert isinstance(th, quirk.NamronThermostatCluster)
    assert isinstance(device.endpoints[1].on_off, quirk.NamronOnOffCluster)


def test_control_sequence_is_heating_only(device):
    th = _thermostat(device)
    assert th.get("ctrl_sequence_of_oper") == ControlSequenceOfOperation.Heating_Only


def test_attribute_mapping(device):
    th = _thermostat(device)
    assert th.find_attribute("work_mode").id == 0x001C
    assert th.find_attribute("system_mode").id == quirk.VIRTUAL_SYSTEM_MODE_ID
    # Nedre grense (0x0005) skal leses av ZHA som min_heat_setpoint_limit
    assert th.find_attribute("min_heat_setpoint_limit").id == 0x0005
    assert th.find_attribute("abs_max_heat_setpoint_limit").id == 0x0004
    # Verifisert på enhet: 0x8000+ sendes uten produsentkode
    assert th.find_attribute("window_open").is_manufacturer_specific is False


def test_work_mode_report_does_not_touch_system_mode(device):
    th = _thermostat(device)
    _report(th, 0x001C, quirk.NamronWorkMode.Borte)
    assert th.get("work_mode") == quirk.NamronWorkMode.Borte
    assert th.get("system_mode") is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(0x0000, RunningState.Heat_State_On), (0x0010, RunningState.Idle)],
)
def test_relay_state_translated(device, raw, expected):
    th = _thermostat(device)
    _report(th, Thermostat.AttributeDefs.running_state.id, raw)
    assert th.get("running_state") == expected


def test_on_off_report_drives_virtual_system_mode(device):
    th = _thermostat(device)
    on_off = device.endpoints[1].on_off
    _report(on_off, OnOff.AttributeDefs.on_off.id, t.Bool.true)
    assert th.get("system_mode") == SystemMode.Heat
    _report(on_off, OnOff.AttributeDefs.on_off.id, t.Bool.false)
    assert th.get("system_mode") == SystemMode.Off


def test_write_system_mode_sends_on_off_command(device):
    th = _thermostat(device)
    on_off = device.endpoints[1].on_off
    default_rsp = mock.MagicMock(status=foundation.Status.SUCCESS)

    with (
        mock.patch.object(on_off, "on", mock.AsyncMock(return_value=default_rsp)) as on,
        mock.patch.object(on_off, "off", mock.AsyncMock(return_value=default_rsp)) as off,
        mock.patch.object(th, "request", mock.AsyncMock()) as request,
    ):
        res = asyncio.run(th.write_attributes({"system_mode": SystemMode.Off}))
        assert res[0][0].status == foundation.Status.SUCCESS
        off.assert_awaited_once()
        assert th.get("system_mode") == SystemMode.Off

        asyncio.run(th.write_attributes({"system_mode": SystemMode.Heat}))
        on.assert_awaited_once()
        assert th.get("system_mode") == SystemMode.Heat

        # Ingenting skal gå til Thermostat-clusteret på lufta
        request.assert_not_awaited()


def test_write_unsupported_system_mode_rejected(device):
    th = _thermostat(device)
    res = asyncio.run(th.write_attributes({"system_mode": SystemMode.Cool}))
    assert res[0][0].status == foundation.Status.INVALID_VALUE


def test_read_system_mode_reads_on_off(device):
    th = _thermostat(device)
    on_off = device.endpoints[1].on_off

    async def fake_read(attrs, **kwargs):
        on_off._update_attribute(OnOff.AttributeDefs.on_off.id, t.Bool.true)
        return {"on_off": t.Bool.true}, {}

    with mock.patch.object(on_off, "read_attributes", side_effect=fake_read):
        success, failure = asyncio.run(th.read_attributes(["system_mode"]))

    assert success == {"system_mode": SystemMode.Heat}
    assert failure == {}
    assert th.get("system_mode") == SystemMode.Heat


def test_namron_attributes_written_without_manufacturer_code(device):
    th = _thermostat(device)
    with mock.patch.object(
        th,
        "request",
        mock.AsyncMock(
            return_value=[
                [foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]
            ]
        ),
    ) as request:
        asyncio.run(th.write_attributes({"away_setpoint": 180}))

    assert request.await_args.kwargs["manufacturer"] is None


def test_configure_reporting_skips_virtual_system_mode(device):
    th = _thermostat(device)
    system_mode = th.find_attribute("system_mode")
    work_mode = th.find_attribute("work_mode")
    cfg = mock.sentinel.cfg

    with mock.patch(
        "zigpy.zcl.Cluster.configure_reporting_multiple",
        mock.AsyncMock(return_value={work_mode: foundation.Status.SUCCESS}),
    ) as parent:
        res = asyncio.run(
            th.configure_reporting_multiple({system_mode: cfg, work_mode: cfg})
        )

    assert parent.await_args.args[-1] == {work_mode: cfg}
    assert res[system_mode] == foundation.Status.SUCCESS


def _ok_request():
    return mock.AsyncMock(
        return_value=[[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
    )


def _written(request_mock) -> list[tuple[int, int]]:
    """(attrid, verdi) for hvert Write Attributes-kall, i rekkefølge."""
    out = []
    for call in request_mock.await_args_list:
        for record in call.args[3]:
            out.append((record.attrid, int(record.value.value)))
    return out


def test_factory_reset_not_defined(device):
    th = _thermostat(device)
    assert 0x8030 not in th.attributes
    with pytest.raises(KeyError):
        th.find_attribute("factory_reset")


# --- Skjermelementer -----------------------------------------------------------------


def test_display_bitmap_report_updates_bit_switches(device):
    th = _thermostat(device)
    value = quirk.NamronDisplayElements.Humidity | quirk.NamronDisplayElements.Date
    _report(th, quirk.ACTIVE_DISPLAY_ID, value)
    assert th.get("display_active_humidity") is t.Bool.true
    assert th.get("display_active_date") is t.Bool.true
    assert th.get("display_active_time") is t.Bool.false
    # Hvile-bitmasken er ikke rørt
    assert th.get("display_idle_humidity") is None


def test_display_bit_write_is_read_modify_write(device):
    th = _thermostat(device)
    _report(th, quirk.IDLE_DISPLAY_ID, 0x3F)

    with mock.patch.object(th, "request", _ok_request()) as request:
        res = asyncio.run(
            th.write_attributes(
                {"display_idle_time": False, "display_idle_connectivity": False}
            )
        )

    assert res[0][0].status == foundation.Status.SUCCESS
    # Én skriving av hele bitmasken, med begge bitene fjernet
    assert _written(request) == [(quirk.IDLE_DISPLAY_ID, 0x3F & ~0x02 & ~0x20)]
    assert request.await_args.kwargs["manufacturer"] is None
    assert th.get("display_idle_time") is t.Bool.false
    assert th.get("display_idle_humidity") is t.Bool.true


def test_display_bit_read_uses_source_bitmap(device):
    th = _thermostat(device)

    async def fake_read(attrs, **kwargs):
        th._update_attribute(quirk.ACTIVE_DISPLAY_ID, 0x10)
        return {"active_display_elements": 0x10}, {}

    with mock.patch("zigpy.zcl.Cluster.read_attributes", side_effect=fake_read):
        success, failure = asyncio.run(
            th.read_attributes(["display_active_set_temperature", "display_active_day"])
        )

    assert success == {
        "display_active_set_temperature": t.Bool.true,
        "display_active_day": t.Bool.false,
    }
    assert failure == {}


# --- PIN -----------------------------------------------------------------------------


def test_encode_pin():
    assert quirk.encode_pin(5678, 1234) == 0x56781234
    assert quirk.encode_pin(12, 0) == 0x00120000  # ledende nuller beholdes
    assert quirk.encode_pin(0, 0) == 0
    with pytest.raises(ValueError):
        quirk.encode_pin(10000, 0)


def test_set_pin_writes_encoded_value_and_clears_local(device):
    th = _thermostat(device)
    asyncio.run(th.write_attributes({"pin_current": 1234, "pin_new": 5678}))
    assert th.get("pin_new") == 5678

    with mock.patch.object(th, "request", _ok_request()) as request:
        res = asyncio.run(th.write_attributes({"pin_apply": 1}))

    assert res[0][0].status == foundation.Status.SUCCESS
    assert _written(request) == [(0x8051, 0x56781234)]
    assert th.get("pin_current") == 0
    assert th.get("pin_new") == 0


def test_invalid_pin_rejected(device):
    th = _thermostat(device)
    res = asyncio.run(th.write_attributes({"pin_new": 12345}))
    assert res[0][0].status == foundation.Status.INVALID_VALUE


def test_pin_never_sent_on_air_when_stored(device):
    th = _thermostat(device)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"pin_current": 1111}))
    request.assert_not_awaited()


# --- Tidssynk ------------------------------------------------------------------------


def test_local_timestamp_is_wall_clock():
    from datetime import datetime, timedelta, timezone

    oslo_summer = datetime(2026, 7, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    # 12:00 lokal tid, ikke 10:00 UTC
    assert quirk.local_timestamp(oslo_summer) == int(
        (datetime(2026, 7, 1, 12, 0) - datetime(1970, 1, 1)).total_seconds()
    )


def test_sync_time_writes_value_then_flag(device):
    th = _thermostat(device)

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
    assert _written(request) == [(0x800B, 1_800_000_000), (0x800A, 1)]


def test_auto_time_report_triggers_sync_once(device):
    th = _thermostat(device)

    async def run():
        with (
            mock.patch.object(th, "reply", mock.AsyncMock()),
            mock.patch.object(th, "sync_time", mock.AsyncMock()) as sync,
        ):
            for _ in range(2):
                with th._quirk_attribute_update(0x8022, None):
                    th._update_attribute(0x8022, t.Bool.true)
                # sync_time er mocket, så marker synk som utført
                th._last_time_sync = __import__("time").monotonic()
                await asyncio.sleep(0)
        return sync

    sync = asyncio.run(run())
    assert sync.await_count == 1


def test_auto_time_off_does_not_sync(device):
    th = _thermostat(device)
    with mock.patch.object(th, "create_catching_task") as task:
        with th._quirk_attribute_update(0x8022, None):
            th._update_attribute(0x8022, t.Bool.false)
    task.assert_not_called()


def test_device_time_request_report_triggers_sync(device):
    """Enheten rapporterer 0x800A = true uten produsentkode for å be om tid."""
    th = _thermostat(device)
    with mock.patch.object(th, "create_catching_task") as task:
        _report(th, 0x800A, t.Bool.true)
    coros = [c.args[0] for c in task.call_args_list]
    names = [c.__qualname__ for c in coros]
    for c in coros:
        c.close()
    assert names.count("NamronThermostatCluster.sync_time") == 1


# --- Settpunkt per arbeidsmodus ------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "src", "raw", "expected"),
    [
        (quirk.NamronWorkMode.Manuell, 0x0012, 2150, 2150),
        (quirk.NamronWorkMode.Hjem, 0x8039, 220, 2200),
        (quirk.NamronWorkMode.Borte, 0x8036, 180, 1800),
        (quirk.NamronWorkMode.Natt, 0x803B, 175, 1750),
        (quirk.NamronWorkMode.Ferie, 0x8013, 1000, 1000),
    ],
)
def test_setpoint_follows_work_mode(device, mode, src, raw, expected):
    th = _thermostat(device)
    _report(th, src, raw)
    _report(th, 0x001C, mode)
    assert th.get("occupied_heating_setpoint") == expected


def test_setpoint_switches_source_when_mode_changes(device):
    """Verifisert på enhet: Hjem-modus med 0x0012 = 0 og 0x8039 = 220."""
    th = _thermostat(device)
    _report(th, 0x0012, 0)
    _report(th, 0x8039, 220)
    _report(th, 0x8036, 180)
    _report(th, 0x001C, quirk.NamronWorkMode.Hjem)
    assert th.get("occupied_heating_setpoint") == 2200
    _report(th, 0x001C, quirk.NamronWorkMode.Borte)
    assert th.get("occupied_heating_setpoint") == 1800
    # Ny verdi fra enheten for aktiv modus slår igjennom
    _report(th, 0x8036, 160)
    assert th.get("occupied_heating_setpoint") == 1600


def test_setpoint_write_goes_to_active_mode_in_its_units(device):
    th = _thermostat(device)
    _report(th, 0x8039, 220)
    _report(th, 0x001C, quirk.NamronWorkMode.Hjem)

    with mock.patch.object(th, "request", _ok_request()) as request:
        res = asyncio.run(th.write_attributes({"occupied_heating_setpoint": 2350}))

    assert res[0][0].status == foundation.Status.SUCCESS
    assert _written(request) == [(0x8039, 235)]  # 0,1 °C
    assert th.get("occupied_heating_setpoint") == 2350


def test_setpoint_write_manual_mode_uses_0x0012(device):
    th = _thermostat(device)
    _report(th, 0x001C, quirk.NamronWorkMode.Manuell)
    with mock.patch.object(th, "request", _ok_request()) as request:
        asyncio.run(th.write_attributes({"occupied_heating_setpoint": 2050}))
    assert _written(request) == [(0x0012, 2050)]


def test_reporting_disables_useless_attributes_and_maps_setpoint(device):
    th = _thermostat(device)
    _report(th, 0x001C, quirk.NamronWorkMode.Hjem)
    defs = Thermostat.AttributeDefs
    cfg = mock.sentinel.cfg
    config = {
        th.find_attribute("local_temperature"): cfg,
        th.find_attribute("occupied_heating_setpoint"): cfg,
        th.find_attribute(defs.pi_cooling_demand.id): cfg,
        th.find_attribute(defs.occupied_cooling_setpoint.id): cfg,
    }
    with mock.patch(
        "zigpy.zcl.Cluster.configure_reporting_multiple", mock.AsyncMock(return_value={})
    ) as parent:
        res = asyncio.run(th.configure_reporting_multiple(config))

    disable_call, config_call = parent.await_args_list
    disabled = disable_call.args[-1]
    assert {a.id for a in disabled} == {
        defs.pi_cooling_demand.id,
        defs.occupied_cooling_setpoint.id,
    }
    assert all(c.max_interval == 0xFFFF for c in disabled.values())
    # Settpunktet rapporteres fra kilden for aktiv modus (Hjem = 0x8039)
    assert {a.id for a in config_call.args[-1]} == {0x0000, 0x8039}
    assert all(s == foundation.Status.SUCCESS for s in res.values())


def test_configuration_reads_all_namron_attributes(device):
    th = _thermostat(device)
    on_off = device.endpoints[1].on_off
    with (
        mock.patch.object(th, "read_attributes", mock.AsyncMock(return_value=({}, {}))) as read,
        mock.patch.object(on_off, "bind", mock.AsyncMock()),
        mock.patch.object(on_off, "configure_reporting", mock.AsyncMock()),
    ):
        asyncio.run(th.apply_custom_configuration())

    names = set(read.await_args.args[0])
    assert {"window_detection", "home_setpoint", "work_mode", "manual_setpoint"} <= names
    assert {"min_heat_setpoint_limit", "abs_max_heat_setpoint_limit"} <= names
    # Virtuelle attributter leses aldri fra enheten
    assert not names & {"system_mode", "occupied_heating_setpoint", "pin_new"}


def test_rarely_used_entities_disabled_by_default():
    meta = {
        m.translation_key: m.initially_disabled
        for m in quirk.namron_thermostat.entity_metadata
    }
    assert meta["pin_new"] is True
    assert meta["display_idle_time"] is True
    assert meta["external_sensor_type"] is True
    # Ofte brukt skal være synlig
    assert meta["work_mode"] is False
    assert meta["display_active_time"] is False
    assert meta["home_setpoint"] is False
    # Appens %-velger i effektregulator-modus skriver til denne
    assert meta["regulator_percentage"] is False


def test_norwegian_option_labels():
    assert quirk.NamronControlMode(0x01).name == "Effektregulator"
    assert quirk.NamronTheme(0x00).name == "Mørk"


def test_hysteresis_is_hundredths_of_a_degree():
    # Enheten rapporterer 50 når displayet viser 0,5 °C (avvik fra dokumentasjonen)
    meta = {
        m.translation_key: m
        for m in quirk.namron_thermostat.entity_metadata
        if getattr(m, "translation_key", None) == "hysteresis"
    }
    assert meta["hysteresis"].multiplier == 0.01
    assert (meta["hysteresis"].min, meta["hysteresis"].max) == (0.5, 5)



def test_local_temperature_is_a_measurement_sensor():
    # Gir langtidsstatistikk i HA (Innsikt-fanen) - klimakortets attributt gjør ikke det.
    meta = next(
        m
        for m in quirk.namron_thermostat.entity_metadata
        if getattr(m, "translation_key", None) == "local_temperature"
    )
    assert meta.attribute_name == "local_temperature"
    assert meta.divisor == 100
    assert meta.state_class == "measurement"
    assert meta.device_class == "temperature"


def test_min_setpoint_limit_has_namron_range():
    # ZHA sin MinHeatSetpointLimit gir -273..327 uten 0x0003/0x0006 - erstattes med 5-40
    from zha.application.platforms.number import MinHeatSetpointLimit

    replaced = quirk.namron_thermostat.replaced_entities
    assert any(
        r.base_cls is MinHeatSetpointLimit
        and r.entity_cls is quirk.NamronMinHeatSetpointLimit
        for r in replaced
    )
    assert quirk.MIN_SETPOINT_LIMIT_RANGE == (5, 40)


def test_device_report_starts_regulation_poll_without_loop_is_safe(device):
    # Utenfor en event-loop (f.eks. ved oppstart fra cache) skal ingenting krasje.
    th = _thermostat(device)
    with th._quirk_attribute_update(0x0000, None):
        th._update_attribute(0x0000, 2100)
    assert th._regulation_poll_handle is None


def test_device_report_schedules_regulation_poll(device):
    device.application.devices = {device.ieee: device}
    th = _thermostat(device)

    async def run():
        with th._quirk_attribute_update(0x0000, None):
            th._update_attribute(0x0000, 2100)
        handle = th._regulation_poll_handle
        assert handle is not None
        delay = handle.when() - asyncio.get_running_loop().time()
        handle.cancel()
        return delay

    delay = asyncio.run(run())
    assert 0 < delay <= quirk.REGULATION_POLL_INTERVAL


def test_regulation_poll_reads_mode_and_level_then_reschedules(device):
    th = _thermostat(device)

    async def run():
        with mock.patch.object(
            th, "read_attributes", mock.AsyncMock(return_value=({}, {}))
        ) as read:
            await th.poll_regulation()
        handle = th._regulation_poll_handle
        assert handle is not None
        handle.cancel()
        return read

    read = asyncio.run(run())
    assert read.await_args.args[0] == ["control_mode", "regulator_percentage", "work_mode"]
    assert read.await_args.kwargs["allow_cache"] is False


def test_regulation_poll_survives_read_failure(device):
    th = _thermostat(device)

    async def run():
        with mock.patch.object(
            th, "read_attributes", mock.AsyncMock(side_effect=TimeoutError)
        ):
            await th.poll_regulation()
        handle = th._regulation_poll_handle
        assert handle is not None  # prøver igjen neste runde
        handle.cancel()

    asyncio.run(run())


def test_control_mode_and_level_request_reporting():
    meta = {
        getattr(m, "translation_key", None): m
        for m in quirk.namron_thermostat.entity_metadata
    }
    for key in ("namron_control_mode", "regulator_percentage"):
        assert meta[key].reporting_config is not None, key


def test_replaced_cluster_stops_polling(device):
    # Etter reconfigure er enheten et nytt objekt - den gamle instansen skal ikke polle.
    device.application.devices = {}
    th = _thermostat(device)

    async def run():
        with th._quirk_attribute_update(0x0000, None):
            th._update_attribute(0x0000, 2100)
        assert th._regulation_poll_handle is None
        with mock.patch.object(th, "poll_regulation", mock.AsyncMock()) as poll:
            th._regulation_poll_tick()
            await asyncio.sleep(0)
        return poll

    assert asyncio.run(run()).await_count == 0
