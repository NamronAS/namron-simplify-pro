"""Tester for Namron Simplify trådløs bryter (4512793 / 4512794)."""

from __future__ import annotations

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

# Upstream-quirken registreres først, slik som i HA (innebygde før custom).
import zhaquirks.namron.remote_4512793  # noqa: F401
from zha.quirks import DEVICE_REGISTRY
from zhaquirks.const import DOUBLE_PRESS, LONG_PRESS, LONG_RELEASE, SHORT_PRESS

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_remote_4512793.py"
_spec = importlib.util.spec_from_file_location("namron_remote_4512793", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str) -> zigpy.device.Device:
    """Signatur som lest fra enhet 2026-12-02 (bryter satt til 3 kanaler)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:04"), 0x1237)
    dev.manufacturer = "Namron AS"
    dev.model = model
    for ep_id in (1, 2, 3):
        ep = dev.add_endpoint(ep_id)
        ep.profile_id = 0x0104
        ep.device_type = 0x0104
        ep.add_input_cluster(Basic.cluster_id)
        ep.add_input_cluster(Identify.cluster_id)
        for cluster in (Identify, OnOff, LevelControl):
            ep.add_output_cluster(cluster.cluster_id)
        if ep_id == 1:
            for cluster_id in (PowerConfiguration.cluster_id, PollControl.cluster_id, 0xE004):
                ep.add_input_cluster(cluster_id)
            for cluster in (Groups, Scenes, Ota):
                ep.add_output_cluster(cluster.cluster_id)
            ep.add_output_cluster(0x1000)
        ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture(params=["4512793", "4512794"])
def device(request):
    return DEVICE_REGISTRY.resolve(_make_device(request.param))


def _remote(device) -> quirk.NamronRemoteCluster:
    return device.endpoints[1].in_clusters[0xE004]


def _send(cluster, payload: bytes) -> mock.MagicMock:
    """Kjør en rå ZCL-ramme (som fra enheten) gjennom clusteret og returner lytter-mock."""
    hdr, args = cluster.deserialize(payload)
    with mock.patch.object(cluster, "listener_event") as listener:
        cluster.handle_cluster_request(hdr, args)
    return listener


def test_our_quirk_overrides_upstream(device):
    assert isinstance(_remote(device), quirk.NamronRemoteCluster)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # Rammer fanget fra enheten 2026-12-02 (frame control 0x19, cmd 0x00, knapp, handling)
        (b"\x19\x07\x00\x01\x01", f"button_1_{SHORT_PRESS}"),
        (b"\x19\x09\x00\x01\x08", f"button_1_{DOUBLE_PRESS}"),
        (b"\x19\x0a\x00\x01\x02", f"button_1_{LONG_PRESS}"),
        (b"\x19\x0c\x00\x01\x04", f"button_1_{LONG_RELEASE}"),
        (b"\x19\x10\x00\x06\x01", f"button_6_{SHORT_PRESS}"),
    ],
)
def test_button_frames_become_events(device, raw, expected):
    listener = _send(_remote(device), raw)
    listener.assert_called_once()
    assert listener.call_args.args[1] == expected


def test_unknown_action_is_ignored(device):
    listener = _send(_remote(device), b"\x19\x11\x00\x01\x10")
    listener.assert_not_called()


def test_triggers_cover_all_buttons_and_press_types(device):
    triggers = device.device_automation_triggers
    for button in range(1, 7):
        for press_type in (SHORT_PRESS, DOUBLE_PRESS, LONG_PRESS, LONG_RELEASE):
            key = (press_type, f"button_{button}")
            assert triggers[key]["command"] == f"button_{button}_{press_type}"
