"""Tester for Namron Zigbee-sensorer 4512762 (dør/vindu), 4512763 (bevegelse),
4512764 (vannlekkasje) og 4512765 (temperatur/fuktighet)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.general import (
    Alarms,
    Basic,
    BinaryInput,
    BinaryOutput,
    DeviceTemperature,
    Groups,
    Identify,
    LevelControl,
    Ota,
    PowerConfiguration,
    Scenes,
)
from zigpy.zcl.clusters.homeautomation import Diagnostic
from zigpy.zcl.clusters.measurement import (
    IlluminanceMeasurement,
    OccupancySensing,
    RelativeHumidity,
    TemperatureMeasurement,
)
from zigpy.zcl.clusters.security import IasZone

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_sensors_4512762.py"
_spec = importlib.util.spec_from_file_location("namron_sensors_4512762", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)

ZoneStatus = IasZone.ZoneStatus

# Endepunktlistene i Homey-driverne (driver.compose.json), ikke lest fra enhet.
_COMMON = (Basic, PowerConfiguration, DeviceTemperature, Identify, Groups, Scenes, BinaryInput, BinaryOutput)
SIGNATURES = {
    "4512762": (*_COMMON, Alarms, TemperatureMeasurement, RelativeHumidity, OccupancySensing, IasZone, Diagnostic),
    "4512763": (
        *_COMMON, IlluminanceMeasurement, TemperatureMeasurement, RelativeHumidity, OccupancySensing,
        IasZone, Diagnostic,
    ),
    "4512764": (Basic, PowerConfiguration, IasZone, Diagnostic),
    "4512765": (*_COMMON, LevelControl, TemperatureMeasurement, RelativeHumidity, OccupancySensing, Diagnostic),
}


def _make_device(model: str, manufacturer: str = "Namron AS") -> zigpy.device.Device:
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:20"), 0x1250)
    dev.manufacturer = manufacturer
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0402  # IAS Zone
    for cluster in SIGNATURES[model]:
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


def _resolve(model: str, manufacturer: str = "Namron AS") -> zigpy.device.Device:
    return DEVICE_REGISTRY.resolve(_make_device(model, manufacturer))


@pytest.mark.parametrize("model", list(SIGNATURES))
@pytest.mark.parametrize("manufacturer", quirk.NAMRON_MANUFACTURERS)
def test_quirk_applies_to_all_manufacturer_spellings(model, manufacturer):
    assert type(_resolve(model, manufacturer)) is not zigpy.device.Device


def test_quirk_does_not_apply_to_other_vendor():
    assert type(_resolve("4512762", "Other AS")) is zigpy.device.Device


@pytest.mark.parametrize(
    ("model", "removed", "kept"),
    [
        (
            "4512762",
            {BinaryInput, BinaryOutput, OccupancySensing, TemperatureMeasurement, RelativeHumidity},
            {IasZone, PowerConfiguration},
        ),
        (
            "4512763",
            {BinaryInput, BinaryOutput, OccupancySensing, TemperatureMeasurement, RelativeHumidity,
             IlluminanceMeasurement},
            {IasZone, PowerConfiguration},
        ),
        (
            "4512765",
            {BinaryInput, BinaryOutput, OccupancySensing, LevelControl},
            {TemperatureMeasurement, RelativeHumidity, PowerConfiguration},
        ),
        ("4512764", set(), {IasZone, PowerConfiguration}),
    ],
)
def test_phantom_clusters_removed(model, removed, kept):
    in_clusters = _resolve(model).endpoints[1].in_clusters
    for cluster in removed:
        assert cluster.cluster_id not in in_clusters, cluster.name
    for cluster in kept:
        assert cluster.cluster_id in in_clusters, cluster.name


@pytest.mark.parametrize(
    ("builder", "has_tamper"),
    [
        (quirk.namron_door_sensor, True),
        (quirk.namron_motion_sensor, True),
        (quirk.namron_leak_sensor, False),
        (quirk.namron_climate_sensor, False),
    ],
)
def test_tamper_entity(builder, has_tamper):
    tamper = [m for m in builder.entity_metadata if m.unique_id_suffix == "tamper"]
    assert bool(tamper) is has_tamper
    if has_tamper:
        (meta,) = tamper
        assert meta.attribute_name == "zone_status"
        assert meta.cluster_id == IasZone.cluster_id
        assert meta.device_class == "tamper"


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (ZoneStatus(0), False),
        (ZoneStatus.Alarm_1, False),
        (ZoneStatus.Tamper, True),
        (ZoneStatus.Alarm_1 | ZoneStatus.Tamper | ZoneStatus.Battery, True),
    ],
)
def test_tamper_bit(status, expected):
    assert quirk.is_tampered(status) is expected


# --- Bevegelse: selvnullstilling -----------------------------------------------------


@pytest.fixture
def motion_zone(monkeypatch):
    monkeypatch.setattr(quirk.NamronMotionZone, "reset_s", 0.01)
    zone = _resolve("4512763").endpoints[1].in_clusters[IasZone.cluster_id]
    assert isinstance(zone, quirk.NamronMotionZone)
    return zone


def test_motion_resets_after_timeout_and_keeps_tamper(motion_zone):
    async def _run():
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1 | ZoneStatus.Tamper)
        assert motion_zone.get(quirk.ZONE_STATUS_ID) & ZoneStatus.Alarm_1
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert motion_zone.get(quirk.ZONE_STATUS_ID) == ZoneStatus.Tamper


def test_new_motion_restarts_timer(motion_zone, monkeypatch):
    monkeypatch.setattr(quirk.NamronMotionZone, "reset_s", 0.05)

    async def _run():
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        await asyncio.sleep(0.03)
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        await asyncio.sleep(0.03)  # 0,06 s etter første - ville vært nullstilt uten restart
        still_on = bool(motion_zone.get(quirk.ZONE_STATUS_ID) & ZoneStatus.Alarm_1)
        await asyncio.sleep(0.05)
        return still_on

    assert asyncio.run(_run()) is True
    assert motion_zone.get(quirk.ZONE_STATUS_ID) == ZoneStatus(0)


def test_device_clear_cancels_timer(motion_zone):
    async def _run():
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus(0))
        assert motion_zone._reset_handle is None
        await asyncio.sleep(0.03)

    asyncio.run(_run())
    assert motion_zone.get(quirk.ZONE_STATUS_ID) == ZoneStatus(0)


def test_motion_without_event_loop_does_not_crash(motion_zone):
    motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
    assert motion_zone._reset_handle is None


# --- Temperatur: ugyldig-verdi ----------------------------------------------------------


@pytest.fixture
def temperature():
    cluster = _resolve("4512765").endpoints[1].in_clusters[TemperatureMeasurement.cluster_id]
    assert isinstance(cluster, quirk.NamronTemperature)
    return cluster


@pytest.mark.parametrize("raw", [-10000, -32768])
def test_invalid_temperature_ignored(temperature, raw):
    temperature.update_attribute(quirk.TEMPERATURE_ID, 2150)
    temperature.update_attribute(quirk.TEMPERATURE_ID, raw)
    assert temperature.get(quirk.TEMPERATURE_ID) == 2150


def test_valid_negative_temperature_kept(temperature):
    temperature.update_attribute(quirk.TEMPERATURE_ID, -1250)
    assert temperature.get(quirk.TEMPERATURE_ID) == -1250


# --- Bevegelse: siste deteksjon -----------------------------------------------------------


def test_last_motion_set_on_every_detection(motion_zone, monkeypatch):
    clock = iter([1_700_000_000, 1_700_000_045])
    monkeypatch.setattr(quirk.time, "time", lambda: next(clock))

    async def _run():
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        first = motion_zone.get(quirk.LAST_MOTION_ID)
        # Ny deteksjon mens bevegelse allerede er på - HA-tilstanden endres ikke, men tiden skal
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        return first, motion_zone.get(quirk.LAST_MOTION_ID)

    assert asyncio.run(_run()) == (1_700_000_000, 1_700_000_045)


def test_last_motion_untouched_by_clear_and_reset(motion_zone, monkeypatch):
    monkeypatch.setattr(quirk.time, "time", lambda: 1_700_000_000)

    async def _run():
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus.Alarm_1)
        monkeypatch.setattr(quirk.time, "time", lambda: 1_800_000_000)
        await asyncio.sleep(0.05)  # selvnullstilling
        motion_zone.update_attribute(quirk.ZONE_STATUS_ID, ZoneStatus(0))  # sensoren nullstiller

    asyncio.run(_run())
    assert motion_zone.get(quirk.LAST_MOTION_ID) == 1_700_000_000


def test_last_motion_sensor_entity():
    (meta,) = [m for m in quirk.namron_motion_sensor.entity_metadata if m.unique_id_suffix == "last_motion"]
    assert meta.attribute_name == "last_motion"
    assert meta.device_class == "timestamp"
    assert meta.entity_type == quirk.EntityType.DIAGNOSTIC
    assert not [m for m in quirk.namron_door_sensor.entity_metadata if m.unique_id_suffix == "last_motion"]


def test_last_motion_converter():
    from datetime import UTC, datetime

    assert quirk.last_motion_time(None) is None
    assert quirk.last_motion_time(0) is None
    assert quirk.last_motion_time(1_700_000_000) == datetime(2023, 11, 14, 22, 13, 20, tzinfo=UTC)
