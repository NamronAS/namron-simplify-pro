"""Namron Simplify Smart puck: dimmer (Zigbee), 4512791.

Firmware: prosjekt D091-GB, produsentkode 0x126A, endepunkt 1.
Kilde for cluster/attributter: resources/device_clusters/D091-GB(4512791).md

Dimmeren følger standard ZCL for på/av, lysstyrke og måling, så ZHA lager lys-, effekt-,
spennings-, strøm- og energientiteter uten hjelp. Quirken legger bare til det ZHA ikke
kjenner:

1. Min Level (0x0002) / Max Level (0x0003) er skrivbare på denne enheten (ZCL sier
   read-only) og fungerer som brukerens trim av dimmeområdet i prosent: min 1-50 %,
   maks 50-100 %. Verifisert på enhet 2026-12-01: skriving lagres, og Current Level
   bruker fortsatt standardskala 0-254 (255 fra HA -> 254, 128 -> 128). Trimmen
   begrenser altså ikke verdiene på lufta - dimmeren skalerer internt.
2. Out Edge (0xB000) = dimmemodus, eksponert som config-velger. Kodingen 0 = bakkant,
   1 = forkant er hentet fra Namron sin Homey-app (NamronLevelControlCluster,
   SrDimmer/HzcDimmer, driver 4512788 - samme leverandørfamilie), ikke fra leverandørens
   D091-dokumentasjon. Fabrikkverdi 0x00 (bakkant) er den trygge standarden for LED.
   TODO: få kodingen bekreftet av leverandøren for D091.
3. RelayType (0xB001, trolig 1-pol/2-pol) og AutoShrink (0xB002, trolig
   autokalibrering) vises bare som skrivebeskyttede diagnostikkverdier (råtall) i
   testfasen. De blir ikke velgere før leverandøren har bekreftet verdiene. Koblingen
   gir ikke svaret: pucken krever alltid nøytral og virker i begge moduser.
   Fabrikkverdier lest fra enhet 2026-12-01: RelayType 0x00, AutoShrink 0x01.
"""

from __future__ import annotations

from typing import Final

import zigpy.types as t
from zigpy.zcl.clusters.general import LevelControl
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import PERCENTAGE, EntityType, QuirkBuilder
from zhaquirks.clusters import CustomCluster

NAMRON_MANUFACTURER = "Namron AS"

# 0xBxxx går uten produsentkode på lufta, selv om noden oppgir 0x126A. Verifisert på
# enhet 2026-12-01: uten kode -> 0x00/0x00/0x01, med kode -> feil.
OUT_EDGE_ID: Final = 0xB000
RELAY_TYPE_ID: Final = 0xB001
AUTO_SHRINK_ID: Final = 0xB002

MIN_LEVEL_RANGE: Final = (1, 50)
MAX_LEVEL_RANGE: Final = (50, 100)


class NamronDimmingMode(t.enum8):
    """Fasesnitt (Out Edge, 0xB000)."""

    Bakkant = 0x00
    Forkant = 0x01


class NamronDimmerLevelControl(CustomCluster, LevelControl):
    """Level Control med skrivbar trim og Namron-attributter."""

    class AttributeDefs(LevelControl.AttributeDefs):
        """Standard + Namron-attributter."""

        # Omdefinert: skrivbar trim i prosent (ZCL: read-only, skala 1-254)
        min_level: Final = ZCLAttributeDef(id=0x0002, type=t.uint8_t, access="rw")
        max_level: Final = ZCLAttributeDef(id=0x0003, type=t.uint8_t, access="rw")

        # Namron-spesifikke, betydning ikke dokumentert (se modul-docstring)
        out_edge: Final = ZCLAttributeDef(
            id=OUT_EDGE_ID,
            type=NamronDimmingMode,
            access="rw",
            is_manufacturer_specific=False,
        )
        relay_type: Final = ZCLAttributeDef(
            id=RELAY_TYPE_ID, type=t.enum8, access="rw", is_manufacturer_specific=False
        )
        auto_shrink: Final = ZCLAttributeDef(
            id=AUTO_SHRINK_ID, type=t.enum8, access="rw", is_manufacturer_specific=False
        )


namron_dimmer = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512791")
    .friendly_name(manufacturer="Namron", model="Simplify Smart puck dimmer")
    .replaces(NamronDimmerLevelControl)
    # ZHA gir energisensoren en engelsk tekst - egen translation_key gir norsk navn
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=0x0702,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
    )
    .number(
        NamronDimmerLevelControl.AttributeDefs.min_level.name,
        LevelControl.cluster_id,
        min_value=MIN_LEVEL_RANGE[0],
        max_value=MIN_LEVEL_RANGE[1],
        step=1,
        unit=PERCENTAGE,
        entity_type=EntityType.CONFIG,
        translation_key="namron_min_level",
        fallback_name="Minimum lysstyrke",
    )
    .number(
        NamronDimmerLevelControl.AttributeDefs.max_level.name,
        LevelControl.cluster_id,
        min_value=MAX_LEVEL_RANGE[0],
        max_value=MAX_LEVEL_RANGE[1],
        step=1,
        unit=PERCENTAGE,
        entity_type=EntityType.CONFIG,
        translation_key="namron_max_level",
        fallback_name="Maksimum lysstyrke",
    )
    .enum(
        NamronDimmerLevelControl.AttributeDefs.out_edge.name,
        NamronDimmingMode,
        LevelControl.cluster_id,
        entity_type=EntityType.CONFIG,
        translation_key="namron_dimming_mode",
        fallback_name="Dimmemodus",
    )
    # Testfase: råverdier, kun lesing (se modul-docstring punkt 3)
    .sensor(
        NamronDimmerLevelControl.AttributeDefs.relay_type.name,
        LevelControl.cluster_id,
        entity_type=EntityType.DIAGNOSTIC,
        attribute_converter=int,
        suggested_display_precision=0,
        translation_key="namron_relay_type",
        fallback_name="Relétype (rå)",
    )
    .sensor(
        NamronDimmerLevelControl.AttributeDefs.auto_shrink.name,
        LevelControl.cluster_id,
        entity_type=EntityType.DIAGNOSTIC,
        attribute_converter=int,
        suggested_display_precision=0,
        translation_key="namron_auto_shrink",
        fallback_name="AutoShrink (rå)",
    )
    .add_to_registry()
)
