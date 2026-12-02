"""Namron Simplify vribryter (Zigbee), 4512798 (og 4512797_98).

Firmware: produsentkode 0x1002 (Silabs-standard, se resources-notat), endepunkt 1.
Kilde for cluster/attributter: resources/device_clusters/4512798-98 - Cluster and Comment.md

Ingen upstream-quirk finnes. Verifisert på enhet 2026-12-02 (modell 4512798):

| Handling              | 0xE004 (knapp 1)   | Standardkommando på endepunkt 1             |
|-----------------------|--------------------|---------------------------------------------|
| Klikk                 | 0x01               | OnOff toggle                                |
| Dobbeltrykk           | 0x08               | -                                           |
| Hold ca. 1 s          | 0x04 (kun slipp)   | - (bytter lysstyrke <-> fargetemperatur)    |
| Vri med klokka        | 0x0A (udokumentert)| Level step opp / Color step_color_temp ned  |
| Vri mot klokka        | 0x0B (udokumentert)| Level step ned / Color step_color_temp opp  |

- Hold sender aldri 0x02 (Hold) - bare 0x04 når modusbyttet skjer.
- 0x0A/0x0B kommer ikke for hvert hakk, og ved rask vridning bare én gang i starten
  (resten samles i store step-verdier). Vri-triggerne bygger derfor på standard
  `step`/`step_color_temp`-kommandoene, som kommer for hver bevegelse. 0x0A/0x0B
  ignoreres.
- Stegstørrelse fra fabrikk: 13 (= 5 % av 254) for lysstyrke, 11 mired for
  fargetemperatur - samme som attributtene 0x0002-0x0005.

Innstillingene i 0xE004 (stegstørrelser, automatisk modusbytte) eksponeres som
config-entiteter. De leses/skrives uten produsentkode (verifisert 2026-12-02,
fabrikkverdier 5 %/5 %/11/11 mired/Manuelt).
Modusen (lysstyrke eller fargetemperatur) ligger bare i enheten og kan ikke leses -
hvilken trigger som utløses, viser hvilken modus den står i. Enheten sover: skriving lykkes bare mens den er våken (trykk på
den rett før/etter).
"""

from __future__ import annotations

from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import LevelControl
from zigpy.zcl.clusters.lighting import Color
from zigpy.zcl.foundation import BaseCommandDefs, ZCLAttributeDef

from zhaquirks.builder import PERCENTAGE, EntityType, QuirkBuilder
from zhaquirks.clusters import CustomCluster
from zhaquirks.const import (
    BUTTON,
    BUTTON_1,
    CLUSTER_ID,
    COMMAND,
    DOUBLE_PRESS,
    ENDPOINT_ID,
    LEFT,
    LONG_PRESS,
    LONG_RELEASE,
    PARAMS,
    PRESS_TYPE,
    RIGHT,
    ROTATED,
    SHORT_PRESS,
    ZHA_SEND_EVENT,
)

NAMRON_MANUFACTURER = "Namron AS"

# Trigger-subtyper for vridning i fargetemperaturmodus
ROTATED_CT: Final = "device_rotated_color_temp"


class NamronRotaryAction(t.enum8):
    """Handling i 0xE004 (bit 0-3 dokumentert, 0x0A/0x0B funnet på enhet)."""

    Press = 0x01
    Hold = 0x02
    Release = 0x04
    DoublePress = 0x08
    RotateRight = 0x0A
    RotateLeft = 0x0B


class NamronLevelColorMode(t.enum8):
    """Automatisk bytte mellom lysstyrke og fargetemperatur (0x0006)."""

    Manuelt = 0x00
    Automatisk = 0x01


PRESS_TYPES: Final = {
    NamronRotaryAction.Press: SHORT_PRESS,
    NamronRotaryAction.Hold: LONG_PRESS,
    NamronRotaryAction.Release: LONG_RELEASE,
    NamronRotaryAction.DoublePress: DOUBLE_PRESS,
}


class NamronRotaryCluster(CustomCluster):
    """Privat cluster 0xE004: knappehendelser + innstillinger for vribryteren."""

    name: str = "Namron Private Remote Cluster"
    cluster_id: t.uint16_t = 0xE004
    ep_attribute: str = "namron_private_remote"

    class AttributeDefs(foundation.BaseAttributeDefs):
        """Attributter fra leverandørens oversikt (alle lagres i NVM)."""

        button_number: Final = ZCLAttributeDef(id=0x0000, type=t.uint8_t, access="r")
        button_support_action: Final = ZCLAttributeDef(
            id=0x0001, type=t.bitmap8, access="r"
        )
        level_up_step: Final = ZCLAttributeDef(id=0x0002, type=t.uint8_t, access="rwp")
        level_down_step: Final = ZCLAttributeDef(
            id=0x0003, type=t.uint8_t, access="rwp"
        )
        color_temp_up_step: Final = ZCLAttributeDef(
            id=0x0004, type=t.uint8_t, access="rwp"
        )
        color_temp_down_step: Final = ZCLAttributeDef(
            id=0x0005, type=t.uint8_t, access="rwp"
        )
        level_color_mode: Final = ZCLAttributeDef(
            id=0x0006, type=NamronLevelColorMode, access="rwp"
        )

    class ClientCommandDefs(BaseCommandDefs):
        """Kommandoer fra vribryteren."""

        button_action: Final = foundation.ZCLCommandDef(
            id=0x00,
            schema={"button": t.uint8_t, "action": NamronRotaryAction},
        )

    def handle_cluster_request(
        self,
        hdr: foundation.ZCLHeader,
        args: Any,
        *,
        dst_addressing: t.AddrMode | None = None,
    ) -> None:
        """Oversett knappehandling til zha_event. Vri-hendelser ignoreres (se docstring)."""
        if hdr.command_id != self.ClientCommandDefs.button_action.id or isinstance(
            args, bytes
        ):
            super().handle_cluster_request(hdr, args, dst_addressing=dst_addressing)
            return

        press_type = PRESS_TYPES.get(args.action)
        if press_type is None:
            return

        self.listener_event(
            ZHA_SEND_EVENT,
            f"{BUTTON_1}_{press_type}",
            {BUTTON: BUTTON_1, PRESS_TYPE: press_type},
        )


def _rotation_trigger(command: str, cluster_id: int, step_mode: int) -> dict[str, Any]:
    return {
        COMMAND: command,
        CLUSTER_ID: cluster_id,
        ENDPOINT_ID: 1,
        PARAMS: {"step_mode": step_mode},
    }


_E004 = NamronRotaryCluster.cluster_id
_A = NamronRotaryCluster.AttributeDefs


def _step_number(builder: QuirkBuilder, attr: ZCLAttributeDef, **kwargs: Any) -> QuirkBuilder:
    return builder.number(
        attr.name, _E004, step=1, entity_type=EntityType.CONFIG, **kwargs
    )


namron_rotary = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512798")
    .applies_to(NAMRON_MANUFACTURER, "4512797_98")
    .friendly_name(manufacturer="Namron", model="Simplify vribryter")
    .replaces(NamronRotaryCluster, endpoint_id=1)
    .device_automation_triggers(
        {
            **{
                (press_type, BUTTON_1): {COMMAND: f"{BUTTON_1}_{press_type}", CLUSTER_ID: _E004}
                for press_type in (SHORT_PRESS, DOUBLE_PRESS, LONG_RELEASE)
            },
            # Lysstyrkemodus: Level step (0 = opp, 1 = ned)
            (ROTATED, RIGHT): _rotation_trigger("step", LevelControl.cluster_id, 0),
            (ROTATED, LEFT): _rotation_trigger("step", LevelControl.cluster_id, 1),
            # Fargetemperaturmodus: step_color_temp (3 = ned i mired = kaldere, 1 = opp)
            (ROTATED_CT, RIGHT): _rotation_trigger("step_color_temp", Color.cluster_id, 3),
            (ROTATED_CT, LEFT): _rotation_trigger("step_color_temp", Color.cluster_id, 1),
        }
    )
    .enum(
        _A.level_color_mode.name,
        NamronLevelColorMode,
        _E004,
        entity_type=EntityType.CONFIG,
        translation_key="namron_level_color_mode",
        fallback_name="Bytte lysstyrke/fargetemperatur",
    )
)

namron_rotary = _step_number(
    namron_rotary, _A.level_up_step, min_value=1, max_value=100, unit=PERCENTAGE,
    translation_key="namron_level_up_step", fallback_name="Steg lysstyrke opp",
)
namron_rotary = _step_number(
    namron_rotary, _A.level_down_step, min_value=1, max_value=100, unit=PERCENTAGE,
    translation_key="namron_level_down_step", fallback_name="Steg lysstyrke ned",
)
namron_rotary = _step_number(
    namron_rotary, _A.color_temp_up_step, min_value=1, max_value=254, unit="mired",
    translation_key="namron_color_temp_up_step", fallback_name="Steg fargetemperatur opp",
)
namron_rotary = _step_number(
    namron_rotary, _A.color_temp_down_step, min_value=1, max_value=254, unit="mired",
    translation_key="namron_color_temp_down_step", fallback_name="Steg fargetemperatur ned",
)
namron_rotary.add_to_registry()
