"""Tester for Namron Simplify Smart puck dimmer (4512791)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import Basic, Identify, LevelControl, OnOff, Ota
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_dimmer_4512791.py"
_spec = importlib.util.spec_from_file_location("namron_dimmer_4512791", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str = "4512791") -> zigpy.device.Device:
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:02"), 0x1235)
    dev.manufacturer = "Namron AS"
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0101
    for cluster in (Basic, Identify, OnOff, LevelControl, Metering, ElectricalMeasurement):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.fixture
def device():
    return DEVICE_REGISTRY.resolve(_make_device())


def _level(device) -> quirk.NamronDimmerLevelControl:
    return device.endpoints[1].level


def test_quirk_applies(device):
    assert isinstance(_level(device), quirk.NamronDimmerLevelControl)


def test_quirk_does_not_apply_to_other_models():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512792"))
    assert not isinstance(dev.endpoints[1].level, quirk.NamronDimmerLevelControl)


@pytest.mark.parametrize("name", ["min_level", "max_level"])
def test_trim_is_writable(device, name):
    access = _level(device).find_attribute(name).access
    assert foundation.ZCLAttributeAccess.Write in access


@pytest.mark.parametrize(
    ("name", "attr_id"),
    [("out_edge", 0xB000), ("relay_type", 0xB001), ("auto_shrink", 0xB002)],
)
def test_namron_attributes_defined(device, name, attr_id):
    assert _level(device).find_attribute(name).id == attr_id


def test_namron_attributes_written_without_manufacturer_code(device):
    lvl = _level(device)
    ok = [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
    with mock.patch.object(lvl, "request", mock.AsyncMock(return_value=ok)) as request:
        asyncio.run(lvl.write_attributes({"max_level": 80}))

    assert request.await_args.kwargs["manufacturer"] is None


def test_out_edge_encoding_matches_homey_app(device):
    # Samme koding som Namron sin Homey-app: 0 = bakkant (trailing), 1 = forkant (leading)
    attr = _level(device).find_attribute("out_edge")
    assert attr.type is quirk.NamronDimmingMode
    assert quirk.NamronDimmingMode(0) == quirk.NamronDimmingMode.Bakkant
    assert quirk.NamronDimmingMode(1) == quirk.NamronDimmingMode.Forkant


def test_standard_level_attributes_unchanged(device):
    lvl = _level(device)
    assert lvl.find_attribute("current_level").id == 0x0000
    assert lvl.find_attribute("on_level").id == 0x0011
