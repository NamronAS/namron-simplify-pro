"""Tester for Namron Simplify vribryter (4512798 / 4512797_98)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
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
