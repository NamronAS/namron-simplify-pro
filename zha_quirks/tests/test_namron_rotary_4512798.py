"""Tester for Namron Simplify vribryter (4512798 / 4512797_98)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import (
    Basic,
    Groups,
    Identify,
    LevelControl,
    OnOff,
    Ota,
    PollControl,
    PowerConfiguration,
    Scenes,
)
from zigpy.zcl.clusters.lighting import Color

from zha.quirks import DEVICE_REGISTRY
from zhaquirks.const import (
    DOUBLE_PRESS,
    LEFT,
    LONG_RELEASE,
    RIGHT,
    ROTATED,
    SHORT_PRESS,
)

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_rotary_4512798.py"
_spec = importlib.util.spec_from_file_location("namron_rotary_4512798", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str) -> zigpy.device.Device:
    """Signatur som lest fra enhet 2026-12-02."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:05"), 0x1238)
    dev.manufacturer = "Namron AS"
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0104
    for cluster_id in (
        Basic.cluster_id,
        PowerConfiguration.cluster_id,
        Identify.cluster_id,
        PollControl.cluster_id,
        0xE004,
    ):
        ep.add_input_cluster(cluster_id)
    for cluster in (Identify, Groups, Scenes, OnOff, LevelControl, Ota, Color):
        ep.add_output_cluster(cluster.cluster_id)
    ep.add_output_cluster(0x1000)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture(params=["4512798", "4512797_98"])
def device(request):
    return DEVICE_REGISTRY.resolve(_make_device(request.param))


def _remote(device) -> quirk.NamronRotaryCluster:
    return device.endpoints[1].in_clusters[0xE004]


def _send(cluster, payload: bytes) -> mock.MagicMock:
    hdr, args = cluster.deserialize(payload)
    with mock.patch.object(cluster, "listener_event") as listener:
        cluster.handle_cluster_request(hdr, args)
    return listener


def test_quirk_applies(device):
    assert isinstance(_remote(device), quirk.NamronRotaryCluster)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Rammer fanget fra enheten 2026-12-02
        (b"\x19\x0e\x00\x01\x01", f"button_1_{SHORT_PRESS}"),
        (b"\x19\x10\x00\x01\x08", f"button_1_{DOUBLE_PRESS}"),
        (b"\x19\x11\x00\x01\x04", f"button_1_{LONG_RELEASE}"),
    ],
)
def test_button_frames_become_events(device, raw, expected):
    listener = _send(_remote(device), raw)
    listener.assert_called_once()
    assert listener.call_args.args[1] == expected


@pytest.mark.parametrize("raw", [b"\x19\x13\x00\x01\x0a", b"\x19\x1f\x00\x01\x0b"])
def test_rotation_in_e004_is_ignored(device, raw):
    # Vridning tas fra step-kommandoene, ikke fra 0xE004 (som er upålitelig)
    _send(_remote(device), raw).assert_not_called()


def test_rotation_triggers_use_step_commands(device):
    triggers = device.device_automation_triggers
    assert triggers[(ROTATED, RIGHT)]["command"] == "step"
    assert triggers[(ROTATED, RIGHT)]["params"] == {"step_mode": 0}
    assert triggers[(ROTATED, LEFT)]["params"] == {"step_mode": 1}
    assert triggers[(quirk.ROTATED_CT, RIGHT)]["command"] == "step_color_temp"
    assert triggers[(quirk.ROTATED_CT, RIGHT)]["params"] == {"step_mode": 3}
    assert triggers[(quirk.ROTATED_CT, LEFT)]["params"] == {"step_mode": 1}


@pytest.mark.parametrize(
    ("name", "attr_id"),
    [
        ("level_up_step", 0x0002),
        ("level_down_step", 0x0003),
        ("color_temp_up_step", 0x0004),
        ("color_temp_down_step", 0x0005),
        ("level_color_mode", 0x0006),
    ],
)
def test_settings_attributes(device, name, attr_id):
    assert _remote(device).find_attribute(name).id == attr_id


# --- Skrivekø (enheten sover) ---

_OK = [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]


def test_device_class_is_sleepy_remote(device):
    assert isinstance(device, quirk.NamronSleepyRemoteDevice)


def test_setting_write_is_queued_not_sent(device):
    remote = _remote(device)
    with mock.patch.object(remote, "request", mock.AsyncMock(return_value=_OK)) as request:
        result = asyncio.run(remote.write_attributes({"level_up_step": 10}))

    request.assert_not_called()
    assert result[0][0].status == foundation.Status.SUCCESS
    assert remote.pending_writes == {0x0002: 10}
    # Optimistisk cache: HA/appen viser ny verdi med en gang
    assert remote.get("level_up_step") == 10


def test_queue_flushed_when_device_wakes(device):
    remote = _remote(device)

    async def _run():
        with mock.patch.object(remote, "request", mock.AsyncMock(return_value=_OK)) as request:
            await remote.write_attributes({"level_up_step": 10, "level_color_mode": 1})
            remote.device_awake()
            await remote._flush_task
            return request

    request = asyncio.run(_run())
    request.assert_awaited_once()
    assert remote.pending_writes == {}


def test_queue_kept_when_device_falls_asleep_again(device):
    remote = _remote(device)

    async def _run():
        failing = mock.AsyncMock(side_effect=TimeoutError("ingen ACK"))
        with mock.patch.object(remote, "request", failing):
            await remote.write_attributes({"color_temp_up_step": 20})
            remote.device_awake()
            await remote._flush_task

    asyncio.run(_run())
    assert remote.pending_writes == {0x0004: 20}


def test_any_packet_from_device_triggers_flush(device):
    remote = _remote(device)
    with (
        mock.patch.object(remote, "device_awake") as awake,
        mock.patch("zigpy.device.Device.packet_received"),
    ):
        device.packet_received(mock.MagicMock())
    awake.assert_called_once()


def test_empty_queue_does_not_send(device):
    remote = _remote(device)

    async def _run():
        with mock.patch.object(remote, "request", mock.AsyncMock(return_value=_OK)) as request:
            remote.device_awake()
            return request

    asyncio.run(_run()).assert_not_called()


# --- Fargetemperatursteg i Kelvin ---


@pytest.mark.parametrize(("kelvin", "mired"), [(200, 11), (100, 6), (1000, 55), (300, 17), (500, 28), (150, 8)])
def test_step_kelvin_to_mired(kelvin, mired):
    assert quirk.step_kelvin_to_mired(kelvin) == mired


def test_factory_default_shows_200_k(device):
    remote = _remote(device)
    remote._update_attribute(0x0004, 11)  # rapport/lesing fra enheten
    assert remote.get("color_temp_up_step_k") == 200


def test_kelvin_write_queues_mired_and_keeps_chosen_value(device):
    remote = _remote(device)
    with mock.patch.object(remote, "request", mock.AsyncMock(return_value=_OK)) as request:
        asyncio.run(remote.write_attributes({"color_temp_up_step_k": 300}))
    request.assert_not_called()
    assert remote.pending_writes == {0x0004: 17}
    # 300 K -> 17 mired -> 310 K, men brukeren valgte 300 og skal se 300
    assert remote.get("color_temp_up_step_k") == 300
    assert remote.get("color_temp_up_step") == 17


def test_device_report_with_other_value_recomputes_kelvin(device):
    remote = _remote(device)
    asyncio.run(remote.write_attributes({"color_temp_down_step_k": 300}))
    remote._update_attribute(0x0005, 28)  # endret fra en annen app
    assert remote.get("color_temp_down_step_k") == 510


def test_kelvin_read_is_answered_locally(device):
    remote = _remote(device)
    remote._update_attribute(0x0004, 11)
    with mock.patch.object(remote, "request", mock.AsyncMock()) as request:
        success, failure = asyncio.run(remote.read_attributes(["color_temp_up_step_k"]))
    request.assert_not_called()
    assert success == {"color_temp_up_step_k": 200}
    assert failure == {}


# --- Lagret kø og synkstatus ---


def test_queue_encoding_roundtrip():
    pending = {0x0002: (10, 5), 0x0004: (17, None)}
    raw = quirk.encode_queue(pending)
    assert raw == "2=10:5;4=17:"
    assert quirk.decode_queue(raw) == pending
    assert quirk.decode_queue(None) == {}
    assert quirk.decode_queue("søppel;2=x:1;3=4:") == {0x0003: (4, None)}


def test_queue_is_stored_in_local_attribute_with_previous_value(device):
    remote = _remote(device)
    remote._update_attribute(0x0002, 5)  # det enheten har
    asyncio.run(remote.write_attributes({"level_up_step": 10}))
    asyncio.run(remote.write_attributes({"level_up_step": 12}))
    # Forrige verdi er fortsatt enhetens 5, ikke den første køverdien 10
    assert remote.get(quirk.QUEUE_ID) == "2=12:5"
    assert quirk.pending_setting_ids(remote.get(quirk.QUEUE_ID)) == "namron_level_up_step"


def test_queue_survives_restart(device):
    # zigpy laster attributtcachen fra databasen før quirken brukes
    remote = _remote(device)
    remote._update_attribute(quirk.QUEUE_ID, "4=17:11")
    assert remote.pending_writes == {0x0004: 17}


def test_pending_sensor_value():
    assert quirk.pending_setting_ids("") == "ingen"
    assert quirk.pending_setting_ids("6=1:0;2=10:5") == "namron_level_up_step,namron_level_color_mode"
    assert quirk.sync_error_text("") == "ingen"


def test_status_attributes_read_locally(device):
    remote = _remote(device)
    with mock.patch.object(remote, "request", mock.AsyncMock()) as request:
        success, failure = asyncio.run(remote.read_attributes(["queued_settings", "sync_error"]))
    request.assert_not_called()
    assert success == {"queued_settings": "", "sync_error": ""}
    assert failure == {}


def test_rejected_value_is_dropped_restored_and_reported(device):
    remote = _remote(device)
    remote._update_attribute(0x0002, 5)
    rejected = [[foundation.WriteAttributesStatusRecord(foundation.Status.INVALID_VALUE, 0x0002)]]

    async def _run():
        request = mock.AsyncMock(side_effect=[rejected, TimeoutError("sovnet")])
        with mock.patch.object(remote, "request", request):
            await remote.write_attributes({"level_up_step": 10, "level_down_step": 7})
            remote.device_awake()
            await remote._flush_task
        return request

    request = asyncio.run(_run())
    assert request.await_count == 2  # skriving + tilbakelesing av den avviste
    assert remote.pending_writes == {}
    assert remote.get("level_up_step") == 5  # tilbake til enhetens verdi
    assert remote.get("level_down_step") == 7  # godtatt
    assert remote.get(quirk.SYNC_ERROR_ID) == "Steg lysstyrke opp ble avvist av enheten (INVALID_VALUE)"


def test_new_write_clears_sync_error(device):
    remote = _remote(device)
    remote._update_attribute(quirk.SYNC_ERROR_ID, "gammel feil")
    asyncio.run(remote.write_attributes({"level_up_step": 10}))
    assert remote.get(quirk.SYNC_ERROR_ID) == ""


def test_value_changed_while_sending_stays_queued(device):
    remote = _remote(device)

    async def _run():
        async def slow_ok(*args, **kwargs):
            # Brukeren endrer igjen mens første sending pågår
            await remote.write_attributes({"level_up_step": 20})
            return _OK

        with mock.patch.object(remote, "request", side_effect=slow_ok):
            await remote.write_attributes({"level_up_step": 10})
            remote.device_awake()
            await remote._flush_task

    asyncio.run(_run())
    assert remote.pending_writes == {0x0002: 20}


def test_status_sensors_exposed():
    meta = {getattr(m, "translation_key", None): m for m in quirk.namron_rotary.entity_metadata}
    for key in ("pending_settings", "sync_error"):
        assert meta[key].entity_type.name == "DIAGNOSTIC"
        # Tekstsensor: ingen enhet (HA krever ellers tallverdi)
        assert meta[key].unit is None
