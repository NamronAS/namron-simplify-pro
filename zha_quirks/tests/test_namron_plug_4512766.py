"""Tester for Namron Zigbee smartplugg 16A (4512766/4512767) og 16A IP44 (4512789)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest import mock

import pytest
import zigpy.device
import zigpy.types as t
from zigpy.zcl.clusters.general import Basic, DeviceTemperature, OnOff, Ota, PollControl
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.smartenergy import Metering

from zha.quirks import DEVICE_REGISTRY

QUIRK_PATH = Path(__file__).resolve().parents[1] / "quirks" / "namron_plug_4512766.py"
_spec = importlib.util.spec_from_file_location("namron_plug_4512766", QUIRK_PATH)
quirk = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(quirk)


def _make_device(model: str) -> zigpy.device.Device:
    """Signatur fra Homey-driverens endepunktliste (ikke lest fra enhet)."""
    app = mock.MagicMock()
    app.get_sequence = mock.MagicMock(return_value=1)
    dev = zigpy.device.Device(app, t.EUI64.convert("aa:bb:cc:dd:ee:ff:00:10"), 0x1240)
    dev.manufacturer = "Namron AS"
    dev.model = model
    ep = dev.add_endpoint(1)
    ep.profile_id = 0x0104
    ep.device_type = 0x0051  # Smart Plug
    for cluster in (Basic, DeviceTemperature, OnOff, PollControl, ElectricalMeasurement, Metering):
        ep.add_input_cluster(cluster.cluster_id)
    ep.add_output_cluster(Ota.cluster_id)
    ep.status = zigpy.endpoint.Status.ZDO_INIT
    dev.status = zigpy.device.Status.ENDPOINTS_INIT
    return dev


@pytest.mark.parametrize("model", ["4512766", "4512767", "4512789"])
def test_quirk_applies(model):
    dev = DEVICE_REGISTRY.resolve(_make_device(model))
    assert type(dev) is not zigpy.device.Device


def test_quirk_does_not_apply_to_other_models():
    dev = DEVICE_REGISTRY.resolve(_make_device("4512768"))
    assert type(dev) is zigpy.device.Device


@pytest.mark.parametrize("model", ["4512766", "4512789"])
def test_standard_clusters_untouched(model):
    ep = DEVICE_REGISTRY.resolve(_make_device(model)).endpoints[1]
    assert type(ep.on_off) is OnOff
    assert type(ep.smartenergy_metering) is Metering
    assert type(ep.electrical_measurement) is ElectricalMeasurement
    assert type(ep.device_temperature) is DeviceTemperature


@pytest.mark.parametrize(
    ("builder", "name"),
    [
        (quirk.namron_plug, "Zigbee smartplugg 16A"),
        (quirk.namron_plug_ip44, "Zigbee smartplugg 16A IP44"),
    ],
)
def test_friendly_name_and_energy_name(builder, name):
    assert builder.friendly_name_metadata.model == name
    assert builder.friendly_name_metadata.manufacturer == "Namron"
    (energy,) = builder.changed_entity_metadata
    assert energy.filter.cluster_id == Metering.cluster_id
    assert energy.filter.unique_id_suffix == "summation_delivered"
    assert energy.new_translation_key == "namron_summation_delivered"
    assert energy.new_fallback_name == "Energiforbruk"
