"""Tester for Namron Simplify Smart puck relé (4512792)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.general import (
    Basic,
    DeviceTemperature,
    Identify,
    OnOff,
    Ota,
)
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_relay_4512792.py"
_spec = importlib.util.spec_from_file_location("namron_relay_4512792", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str) -> zigpy.device.Device:
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:03"), 0x1236)
    dev.manufacturer = "Namron AS"
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0100
    for cluster in (
        Basic,
        DeviceTemperature,
        Identify,
        OnOff,
        Metering,
        ElectricalMeasurement,
    ):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


def test_quirk_registered_for_relay():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512792"))
    assert type(dev) is not zigpy.device.Device  # quirken har slått til


def test_quirk_does_not_apply_to_other_models():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512793"))
    assert type(dev) is zigpy.device.Device


def test_standard_clusters_untouched():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512792"))
    ep = dev.endpoints[1]
    assert type(ep.on_off) is OnOff
    assert type(ep.smartenergy_metering) is Metering
