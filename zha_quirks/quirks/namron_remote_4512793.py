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
  NB (2026-12-02): paret med 2 kanaler viste ZHA-signaturen bare endepunkt 1 og 2, så
  antall endepunkter med utgående On/Off ser ut til å følge kanalvalget. Gatewayen bruker
  det til å tegne bryteren. TODO: verifiser med 1 og 3 kanaler.

Direkte binding (bryter -> lys/relé uten hub): felles bindingskø i namron_binding.py. Hver
kanal (endepunkt) bindes til gatewayens kanalgruppe med On/Off og Level.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.foundation import BaseCommandDefs

from zhaquirks.builder import QuirkBuilder
from zhaquirks.builder import EntityType
from zhaquirks.clusters import CustomCluster
from zhaquirks.device import CustomZigpyDevice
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


def _load_binding_module() -> Any:
    """namron_binding.py i samme mappe, lastet via filsti: ZHA laster custom quirks som løse
    moduler (ikke en pakke), så vanlig import av en nabofil er ikke pålitelig."""
    path = Path(__file__).with_name("namron_binding.py")
    spec = importlib.util.spec_from_file_location(f"{__name__}_namron_binding", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_binding = _load_binding_module()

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


class NamronRemoteCluster(_binding.BindingQueueMixin, CustomCluster):
    """Privat cluster 0xE004: knappehendelser som zha_event + bindingskø for alle kanaler."""

    name: str = "Namron Private Remote Cluster"
    cluster_id: t.uint16_t = 0xE004
    ep_attribute: str = "namron_private_remote"

    BINDING_CLUSTER_IDS = (_binding.ON_OFF, _binding.LEVEL)

    class AttributeDefs(_binding.BindingAttributeDefs):
        """Bare de lokale bindingsattributtene (leverandørens 0x0000/0x0001 brukes ikke)."""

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


class NamronRemoteDevice(CustomZigpyDevice):
    """Sender bindingskøen når bryteren sender noe (= den er våken)."""

    def packet_received(self, packet: Any) -> None:
        super().packet_received(packet)
        _binding.notify_awake(self)


_E004 = NamronRemoteCluster.cluster_id
_A = NamronRemoteCluster.AttributeDefs

namron_remote = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512793")  # hvit
    .applies_to(NAMRON_MANUFACTURER, "4512794")  # sort
    .friendly_name(manufacturer="Namron", model="Simplify trådløs bryter")
    .zigpy_device_class(NamronRemoteDevice)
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
    .sensor(
        _A.binding_state.name, _E004, entity_type=EntityType.DIAGNOSTIC,
        attribute_converter=_binding.bindings_sensor_text,
        translation_key="bindings", fallback_name="Direkte bindinger",
    )
    .sensor(
        _A.binding_error.name, _E004, entity_type=EntityType.DIAGNOSTIC,
        attribute_converter=_binding.binding_error_text,
        translation_key="binding_error", fallback_name="Bindingsfeil",
    )
)
namron_remote.add_to_registry()
