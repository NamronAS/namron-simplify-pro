"""Tester for bindingskøen (namron_binding.py) i bryteren 4512793 og vribryteren 4512798."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
from zigpy.zdo import types as zdo_t

from zha.quirks import DEVICE_REGISTRY

# Gjenbruk enhetsfabrikkene (og quirk-registreringen) fra quirkenes egne tester
import test_namron_remote_4512793 as remote_tests
import test_namron_rotary_4512798 as rotary_tests

_BINDING_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_binding.py"
_spec = importlib.util.spec_from_file_location("namron_binding_under_test", _BINDING_PATH)
binding = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(binding)

ON_OFF, LEVEL, COLOR = 0x0006, 0x0008, 0x0300
OK = [zdo_t.Status.SUCCESS]


@pytest.fixture
def remote():
    device = DEVICE_REGISTRY.resolve(remote_tests._make_device("4512793"))
    return device, device.endpoints[1].in_clusters[0xE004]


@pytest.fixture
def rotary():
    device = DEVICE_REGISTRY.resolve(rotary_tests._make_device("4512798"))
    return device, device.endpoints[1].in_clusters[0xE004]


def _calls(request: mock.AsyncMock) -> list[tuple[str, int, int, int]]:
    """(kommando, endepunkt, cluster, gruppe) per ZDO-kall."""
    result = []
    for call in request.call_args_list:
        command, _ieee, ep, cluster_id, dst = call.args
        assert dst.addrmode == 0x01
        result.append((command.name, ep, cluster_id, dst.nwk))
    return result


async def _settle(cluster) -> None:
    task = cluster._binding_task
    if task is not None:
        await task


def _write(cluster, value: str) -> None:
    async def _run():
        await cluster.write_attributes({"binding_request": value})
        await _settle(cluster)

    asyncio.run(_run())


def test_encode_decode_roundtrip():
    assert binding.encode_bindings({2: 0x1002, 1: 0x1001, 3: 0}) == "1=0x1001;2=0x1002"
    assert binding.decode_bindings("1=0x1001;2=4098;x;3=;0=5;4=0") == {1: 0x1001, 2: 0x1002}
    assert binding.bindings_sensor_text("") == "ingen"
    assert binding.binding_error_text(None) == "ingen"


def test_request_binds_every_channel_with_on_off_and_level(remote):
    device, cluster = remote
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "1=0x1001;2=0x1002")
    assert _calls(request) == [
        ("Bind_req", 1, ON_OFF, 0x1001),
        ("Bind_req", 1, LEVEL, 0x1001),
        ("Bind_req", 2, ON_OFF, 0x1002),
        ("Bind_req", 2, LEVEL, 0x1002),
    ]
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001;2=0x1002"
    assert cluster.pending_bindings == {}


def test_rotary_also_binds_color(rotary):
    device, cluster = rotary
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "1=0x2001")
    assert [c[2] for c in _calls(request)] == [ON_OFF, LEVEL, COLOR]


def test_request_is_local_and_never_written_to_device(remote):
    device, cluster = remote
    with (
        mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)),
        mock.patch.object(cluster, "request", mock.AsyncMock()) as zcl_request,
    ):
        _write(cluster, "1=0x1001")
    zcl_request.assert_not_called()
    success, failure = asyncio.run(cluster.read_attributes(["binding_request", "binding_state"]))
    assert success == {"binding_request": "1=0x1001", "binding_state": "1=0x1001"}
    assert failure == {}


def test_sleeping_switch_keeps_request_until_it_wakes(remote):
    device, cluster = remote

    async def _run():
        asleep = mock.AsyncMock(side_effect=TimeoutError("ingen svar"))
        with mock.patch.object(device.zdo, "request", asleep):
            await cluster.write_attributes({"binding_request": "1=0x1001"})
            await _settle(cluster)
        assert cluster.pending_bindings == {1: 0x1001}
        assert cluster.get(binding.BINDING_ERROR_ID) == ""  # sovende er ikke en feil

        awake = mock.AsyncMock(return_value=OK)
        with (
            mock.patch.object(device.zdo, "request", awake),
            mock.patch("zigpy.device.Device.packet_received"),
        ):
            device.packet_received(mock.MagicMock())  # trippeltrykk
            await _settle(cluster)
        return awake

    awake = asyncio.run(_run())
    assert awake.await_count == 2
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001"


def test_wake_during_running_attempt_triggers_new_round(remote):
    device, cluster = remote

    async def _run():
        gate = asyncio.Event()
        calls = 0

        async def request(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                await gate.wait()
                raise TimeoutError("sovnet")
            return OK

        with (
            mock.patch.object(device.zdo, "request", side_effect=request),
            mock.patch("zigpy.device.Device.packet_received"),
        ):
            await cluster.write_attributes({"binding_request": "1=0x1001"})
            await asyncio.sleep(0)
            device.packet_received(mock.MagicMock())  # våkner mens første forsøk henger
            gate.set()
            await _settle(cluster)

    asyncio.run(_run())
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001"


def test_moving_channel_unbinds_old_group_first(remote):
    device, cluster = remote
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)):
        _write(cluster, "1=0x1001")
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "1=0x1005")
    assert _calls(request) == [
        ("Unbind_req", 1, ON_OFF, 0x1001),
        ("Unbind_req", 1, LEVEL, 0x1001),
        ("Bind_req", 1, ON_OFF, 0x1005),
        ("Bind_req", 1, LEVEL, 0x1005),
    ]


def test_forced_request_rebinds_channels_already_confirmed(remote):
    """Fabrikkreset + ny paring med samme IEEE: quirken tror kanalene er bundet, men bryteren
    har glemt dem. «!» binder på nytt - og avbinder fortsatt kanaler som ikke lenger er ønsket."""
    device, cluster = remote
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)):
        _write(cluster, "1=0x1001;2=0x1002")
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "1=0x1001;2=0x1002")
    assert _calls(request) == []  # uten «!»: ingenting å gjøre
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "!1=0x1001")
    assert _calls(request) == [
        ("Bind_req", 1, ON_OFF, 0x1001),
        ("Bind_req", 1, LEVEL, 0x1001),
        ("Unbind_req", 2, ON_OFF, 0x1002),
        ("Unbind_req", 2, LEVEL, 0x1002),
    ]
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001"
    assert cluster.get(binding.BINDING_REQUEST_ID) == "1=0x1001"
    assert binding.parse_request("!1=0x1001") == (True, {1: 0x1001})
    assert binding.parse_request("1=0x1001") == (False, {1: 0x1001})


def test_removed_channel_is_unbound_and_no_entry_is_ok(remote):
    device, cluster = remote
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)):
        _write(cluster, "1=0x1001;2=0x1002")
    no_entry = mock.AsyncMock(return_value=[zdo_t.Status.NO_ENTRY])
    with mock.patch.object(device.zdo, "request", no_entry) as request:
        _write(cluster, "1=0x1001")
    assert _calls(request) == [("Unbind_req", 2, ON_OFF, 0x1002), ("Unbind_req", 2, LEVEL, 0x1002)]
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001"


def test_rejected_binding_is_reported_and_not_retried_until_new_request(remote):
    device, cluster = remote
    full = mock.AsyncMock(return_value=[zdo_t.Status.TABLE_FULL])
    with mock.patch.object(device.zdo, "request", full):
        _write(cluster, "1=0x1001")
    assert "TABLE_FULL" in cluster.get(binding.BINDING_ERROR_ID)
    assert cluster.pending_bindings == {}
    assert cluster.get(binding.BINDING_STATE_ID) in (None, "")

    async def _wake():
        with (
            mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as req,
            mock.patch("zigpy.device.Device.packet_received"),
        ):
            device.packet_received(mock.MagicMock())
            await _settle(cluster)
        return req

    asyncio.run(_wake()).assert_not_called()

    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)):
        _write(cluster, "1=0x1001")  # ny forespørsel nullstiller avvisningen
    assert cluster.get(binding.BINDING_ERROR_ID) == ""
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x1001"


def test_unknown_channel_is_rejected(remote):
    device, cluster = remote
    with mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)) as request:
        _write(cluster, "7=0x1001")
    request.assert_not_called()
    assert "Kanal 7" in cluster.get(binding.BINDING_ERROR_ID)


def test_rotary_settings_queue_still_works_next_to_bindings(rotary):
    device, cluster = rotary

    async def _run():
        with (
            mock.patch.object(device.zdo, "request", mock.AsyncMock(return_value=OK)),
            mock.patch.object(cluster, "request", mock.AsyncMock()) as zcl_request,
        ):
            await cluster.write_attributes({"binding_request": "1=0x2001", "level_up_step": 10})
            await _settle(cluster)
        return zcl_request

    zcl_request = asyncio.run(_run())
    zcl_request.assert_not_called()  # innstillingen ligger i skrivekøen
    assert cluster.pending_writes == {0x0002: 10}
    assert cluster.get(binding.BINDING_STATE_ID) == "1=0x2001"


@pytest.mark.parametrize(
    "builder", [remote_tests.quirk.namron_remote, rotary_tests.quirk.namron_rotary]
)
def test_binding_sensors_exposed(builder):
    """Gatewayen finner bindingsstatus via disse reserverte translation_key-ene."""
    meta = {getattr(m, "translation_key", None): m for m in builder.entity_metadata}
    assert meta["bindings"].attribute_name == "binding_state"
    assert meta["binding_error"].attribute_name == "binding_error"
