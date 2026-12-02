"""Namron Simplify Smart puck: relé (Zigbee), 4512792.

Firmware: prosjekt S755-G, produsentkode 0x126A, endepunkt 1.
Kilde for cluster/attributter: resources/device_clusters/S755-G(4512792).md

Reléet følger standard ZCL (On/Off, Start Up On Off, Simple Metering, Electrical
Measurement, Device Temperature), så ZHA lager alle entiteter selv. Quirken gir bare
riktig produktnavn og norsk navn på energisensoren.

Verifisert på enhet 2026-12-02: signaturen stemmer med leverandørens oversikt
(endepunkt 1, device type 0x0002 On/Off Output, ingen private clustre). Gatewayen
gir class `socket` med onoff + effekt/strøm/spenning/energi.

TODO: 1-pol/2-pol er ikke eksponert som attributt over Zigbee - avklar med
leverandøren om det velges i maskinvare eller kun via BLE.
TODO: verifiser måleskalering (energi /100, strøm /1000, effekt /1) med kjent last.
"""

from __future__ import annotations

from zigpy.zcl.clusters.smartenergy import Metering

from zhaquirks.builder import QuirkBuilder

NAMRON_MANUFACTURER = "Namron AS"

namron_relay = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512792")
    .friendly_name(manufacturer="Namron", model="Simplify Smart puck relé")
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=Metering.cluster_id,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
    )
    .add_to_registry()
)
