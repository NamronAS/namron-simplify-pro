"""Namron Simplify trådløs bryter (Zigbee), 4512793 (hvit) og 4512794 (sort).

Firmware: prosjekt Y809-GB, produsentkode 0x126A, endepunkt 1-3 (ett per kanal).
Kilde for cluster/attributter: resources/device_clusters/Y809-GB.md

Overstyrer upstream-quirken `zhaquirks.namron.remote_4512793` (zha-quirks 2.4.1), som
mangler dobbeltrykk. ZHA velger sist registrerte quirk, og custom quirks lastes etter
de innebygde. Knappenavn og hendelsesnavn er de samme som upstream, så automasjoner
laget mot upstream-quirken virker uendret.
TODO: send dobbeltrykk upstream til zha-device-handlers, og fjern denne fila når
HA-versjonen vi kjører har fiksen.

Verifisert på enhet 2026-12-02 (bryter bak satt til 3 kanaler):
- Alle knappehendelser kommer som cluster-kommando 0x00 på privat cluster 0xE004,
  endepunkt 1, payload (knapp, handling). Knapp 1-6 = kanal 1 på/av, 2 på/av, 3 på/av.
- Handling er en bit: 0x01 klikk, 0x02 hold, 0x04 slipp etter hold, 0x08 dobbeltrykk
  (samme som Button Support Action 0x0F i leverandørens oversikt). Hold sendes uten
  forutgående klikk.
- I tillegg sender bryteren vanlige On/Off- og Level-kommandoer på kanalens endepunkt
  (on/off, move/move_with_on_off, stop_with_on_off). Disse er for direkte binding til
  lys og trengs ikke når huben styrer.

Kanalvelgeren bak (1/2/3 kanaler), verifisert 2026-12-02 med 1, 2 og 3 kanaler:
- Krever fabrikkreset og ny paring for å byttes.
- Signaturen er uendret (fortsatt 3 endepunkter) - valget ligger i firmware.
- Med 1 kanal sendes knapp 1-2, med 2 kanaler knapp 1-4, med 3 kanaler knapp 1-6,
  alle med fire handlinger. Inaktive knapper er stille. Knappenumrene er de samme i
  alle moduser, så quirken trenger ikke kjenne modusen.
- Ulempe: ZHA viser triggere for alle seks knapper uansett modus. Antall kanaler kan
  ikke leses over Zigbee. TODO: spør leverandøren om en attributt for dette.
"""

from __future__ import annotations

from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.foundation import BaseCommandDefs

from zhaquirks.builder import QuirkBuilder
from zhaquirks.clusters import CustomCluster
from zhaquirks.const import (
    BUTTON,
    BUTTON_1,
    BUTTON_2,
    BUTTON_3,
    BUTTON_4,
    BUTTON_5,
    BUTTON_6,
    CLUSTER_ID,
    COMMAND,
    DOUBLE_PRESS,
    LONG_PRESS,
    LONG_RELEASE,
    PRESS_TYPE,
    SHORT_PRESS,
    ZHA_SEND_EVENT,
)

NAMRON_MANUFACTURER = "Namron AS"


class NamronRemoteButton(t.enum8):
    """Fysisk knapp (kanal 1-3, øvre = på, nedre = av)."""

    TopLeft = 0x01
    BottomLeft = 0x02
    TopMiddle = 0x03
    BottomMiddle = 0x04
    TopRight = 0x05
    BottomRight = 0x06


class NamronRemoteAction(t.enum8):
    """Handling, én bit per type."""

    Press = 0x01
    Hold = 0x02
    Release = 0x04
    DoublePress = 0x08


PRESS_TYPES: Final = {
    NamronRemoteAction.Press: SHORT_PRESS,
    NamronRemoteAction.Hold: LONG_PRESS,
    NamronRemoteAction.Release: LONG_RELEASE,
    NamronRemoteAction.DoublePress: DOUBLE_PRESS,
}

BUTTON_MAPPING: Final = {
    NamronRemoteButton.TopLeft: BUTTON_1,
    NamronRemoteButton.BottomLeft: BUTTON_2,
    NamronRemoteButton.TopMiddle: BUTTON_3,
    NamronRemoteButton.BottomMiddle: BUTTON_4,
    NamronRemoteButton.TopRight: BUTTON_5,
    NamronRemoteButton.BottomRight: BUTTON_6,
}


class NamronRemoteCluster(CustomCluster):
    """Privat cluster 0xE004: knappehendelser som zha_event."""

    name: str = "Namron Private Remote Cluster"
    cluster_id: t.uint16_t = 0xE004
    ep_attribute: str = "namron_private_remote"

    class ClientCommandDefs(BaseCommandDefs):
        """Kommandoer fra bryteren."""

        button_action: Final = foundation.ZCLCommandDef(
            id=0x00,
            schema={"button": NamronRemoteButton, "action": NamronRemoteAction},
        )

    def handle_cluster_request(
        self,
        hdr: foundation.ZCLHeader,
        args: Any,
        *,
        dst_addressing: t.AddrMode | None = None,
    ) -> None:
        """Oversett (knapp, handling) til en navngitt zha_event."""
        if hdr.command_id != self.ClientCommandDefs.button_action.id or isinstance(
            args, bytes
        ):
            super().handle_cluster_request(hdr, args, dst_addressing=dst_addressing)
            return

        button = BUTTON_MAPPING.get(args.button)
        press_type = PRESS_TYPES.get(args.action)
        if button is None or press_type is None:
            return

        self.listener_event(
            ZHA_SEND_EVENT,
            f"{button}_{press_type}",
            {BUTTON: button, PRESS_TYPE: press_type},
        )


namron_remote = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512793")  # hvit
    .applies_to(NAMRON_MANUFACTURER, "4512794")  # sort
    .friendly_name(manufacturer="Namron", model="Simplify trådløs bryter")
    .replaces(NamronRemoteCluster, endpoint_id=1)
    .device_automation_triggers(
        {
            (press_type, button): {
                COMMAND: f"{button}_{press_type}",
                CLUSTER_ID: NamronRemoteCluster.cluster_id,
            }
            for press_type in PRESS_TYPES.values()
            for button in BUTTON_MAPPING.values()
        }
    )
    .add_to_registry()
)
