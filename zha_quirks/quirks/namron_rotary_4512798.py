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
config-entiteter (se «Skrivekø» under). De leses/skrives uten produsentkode (verifisert 2026-12-02,
fabrikkverdier 5 %/5 %/11/11 mired/Manuelt).
Modusen (lysstyrke eller fargetemperatur) ligger bare i enheten og kan ikke leses -
hvilken trigger som utløses, viser hvilken modus den står i.

Fargetemperatursteg i Kelvin:
Enheten lagrer steget i mired (0x0004/0x0005). Namron sin Simplify-app viser det i Kelvin,
100-1000 K, der fabrikkverdien 11 mired = 200 K. Quirken bruker samme faste faktor
(200/11 K per mired) og eksponerer virtuelle Kelvin-attributter (0xFE04/0xFE05, sendes
aldri på lufta). Brukerens valgte Kelvin-verdi huskes, så 300 K vises som 300 K selv om
enheten lagrer nærmeste hele mired (17). Rapporterer enheten en mired-verdi som ikke
passer med den huskede, regnes Kelvin om fra mired (avrundet til nærmeste 10 K).
TODO: bekreft omregningen mot Simplify-appen (f.eks. 500 K og 1000 K -> hvilken mired).

Skrivekø (enheten sover):
Vribryteren er en sovende batterienhet. En skriving mens den sover feiler etter ~10 s
(verifisert 2026-12-02: 502 fra gatewayen). Innstillingene skrives derfor ikke direkte:
- `write_attributes` legger verdien i en kø, oppdaterer cachen med en gang (HA/appen
  viser ny verdi) og svarer SUCCESS.
- Køen tømmes neste gang enheten sender noe som helst (`packet_received` på
  enhetsobjektet) - da er den våken. Sending som ikke kommer fram (enheten sovnet igjen)
  blir liggende til neste gang.
- Køen lagres i en lokal attributt (0xFE10, sendes aldri på lufta). zigpy lagrer
  quirk-satte verdier i databasen, så køen overlever restart av HA - ellers ville cachen
  vist en ny verdi som enheten aldri fikk.
- Avviser enheten en verdi (status != SUCCESS), fjernes den fra køen, forrige verdi
  legges tilbake i cachen, enheten leses på nytt, og feilen legges i 0xFE11.
- zigpy skriver til databasen i batch (~20 s forsinkelse). Restartes HA innenfor det
  vinduet etter en endring, går køen tapt (observert 2026-12-02). Ryddig restart senere
  beholder den (verifisert).
- Enheten våkner også av seg selv: PollControl `checkin` (observert 2026-12-02, køen ble
  levert uten tastetrykk). Intervallet er ikke lest ut. Levering bekreftes av enheten med
  Write_Attributes SUCCESS etterfulgt av Report_Attributes med ny verdi.
- Status eksponeres som to diagnostikk-sensorer med reserverte id-er som gatewayen
  forstår: `pending_settings` (kommaseparerte setting-id-er, ellers «ingen») og
  `sync_error` (feiltekst, ellers «ingen»).

Direkte binding (bryter -> lys uten hub): felles bindingskø i namron_binding.py. Vribryteren
bindes til gatewayens kanalgruppe med On/Off, Level og Color (fargetemperatur), så den styrer
lysstyrke og fargetemperatur direkte. Lamper uten fargetemperatur ignorerer Color-kommandoene.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
from pathlib import Path
from typing import Any, Final

import zigpy.types as t
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import LevelControl
from zigpy.zcl.clusters.lighting import Color
from zigpy.typing import UNDEFINED
from zigpy.zcl.foundation import BaseCommandDefs, ZCLAttributeDef

from zhaquirks.builder import PERCENTAGE, EntityType, QuirkBuilder
from zhaquirks.clusters import CustomCluster
from zhaquirks.device import CustomZigpyDevice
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

_LOGGER = logging.getLogger(__name__)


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

# Innstillinger som går via skrivekøen: attributt-ID -> (setting-id, navn). Setting-id
# = entitetens translation_key, som gatewayen bruker som id.
QUEUED_SETTINGS: Final = {
    0x0002: ("namron_level_up_step", "Steg lysstyrke opp"),
    0x0003: ("namron_level_down_step", "Steg lysstyrke ned"),
    0x0004: ("namron_color_temp_up_step", "Steg fargetemperatur opp"),
    0x0005: ("namron_color_temp_down_step", "Steg fargetemperatur ned"),
    0x0006: ("namron_level_color_mode", "Bytte lysstyrke/fargetemperatur"),
}
QUEUED_ATTR_IDS: Final = frozenset(QUEUED_SETTINGS)

# Lokale attributter for køen og synkstatus (sendes aldri på lufta)
QUEUE_ID: Final = 0xFE10
SYNC_ERROR_ID: Final = 0xFE11
NO_VALUE: Final = "ingen"

Pending = dict[int, tuple[int, int | None]]  # attributt-ID -> (ny verdi, forrige verdi)


def encode_queue(pending: Pending) -> str:
    """Kø -> tekst som zigpy kan lagre, f.eks. «2=10:5;4=17:»."""
    return ";".join(
        f"{attr_id}={new}:{'' if old is None else old}"
        for attr_id, (new, old) in sorted(pending.items())
    )


def decode_queue(raw: Any) -> Pending:
    """Tekst fra `encode_queue` -> kø. Ugyldige deler hoppes over."""
    pending: Pending = {}
    for part in str(raw or "").split(";"):
        try:
            attr_id, values = part.split("=", 1)
            new, old = values.split(":", 1)
            pending[int(attr_id)] = (int(new), int(old) if old else None)
        except ValueError:
            continue
    return pending


def pending_setting_ids(raw: Any) -> str:
    """Sensorverdi for `pending_settings`: setting-id-ene som venter, ellers «ingen»."""
    ids = [QUEUED_SETTINGS[a][0] for a in sorted(decode_queue(raw)) if a in QUEUED_SETTINGS]
    return ",".join(ids) or NO_VALUE


def sync_error_text(raw: Any) -> str:
    """Sensorverdi for `sync_error`."""
    return str(raw) if raw else NO_VALUE

# Fargetemperatursteg: virtuell Kelvin-attributt -> mired-attributt på enheten
CT_UP_STEP_ID: Final = 0x0004
CT_DOWN_STEP_ID: Final = 0x0005
CT_UP_STEP_K_ID: Final = 0xFE04
CT_DOWN_STEP_K_ID: Final = 0xFE05
KELVIN_TO_MIRED: Final = {CT_UP_STEP_K_ID: CT_UP_STEP_ID, CT_DOWN_STEP_K_ID: CT_DOWN_STEP_ID}
MIRED_TO_KELVIN: Final = {v: k for k, v in KELVIN_TO_MIRED.items()}
# Simplify-appen: 200 K = 11 mired (fabrikkverdi), skala 100-1000 K
KELVIN_PER_MIRED: Final = 200 / 11
STEP_K_RANGE: Final = (100, 1000)
STEP_K_STEP: Final = 50


def step_kelvin_to_mired(kelvin: float) -> int:
    """Kelvin-steg -> mired-steg som enheten lagrer (1-254)."""
    # Heltallsregning med halv-opp (200 K = 11 mired eksakt), ikke flyttall-round()
    return max(1, min(254, (int(kelvin) * 11 + 100) // 200))


def step_mired_to_kelvin(mired: int) -> int:
    """Mired-steg fra enheten -> Kelvin, avrundet til nærmeste 10 K."""
    return int(round(mired * KELVIN_PER_MIRED / 10) * 10)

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


class NamronRotaryCluster(_binding.BindingQueueMixin, CustomCluster):
    """Privat cluster 0xE004: knappehendelser + innstillinger + bindingskø for vribryteren."""

    # Kanalgruppen styres med av/på, lysstyrke og fargetemperatur
    BINDING_CLUSTER_IDS = (_binding.ON_OFF, _binding.LEVEL, _binding.COLOR)

    name: str = "Namron Private Remote Cluster"
    cluster_id: t.uint16_t = 0xE004
    ep_attribute: str = "namron_private_remote"

    class AttributeDefs(_binding.BindingAttributeDefs):
        """Attributter fra leverandørens oversikt (alle lagres i NVM) + lokale bindingsattributter."""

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
        # Virtuelle (lokale, sendes aldri på lufta): fargetemperatursteg i Kelvin
        color_temp_up_step_k: Final = ZCLAttributeDef(
            id=CT_UP_STEP_K_ID, type=t.uint16_t, access="rw"
        )
        color_temp_down_step_k: Final = ZCLAttributeDef(
            id=CT_DOWN_STEP_K_ID, type=t.uint16_t, access="rw"
        )
        # Virtuelle: skrivekøen (lagres av zigpy) og siste synkfeil
        queued_settings: Final = ZCLAttributeDef(
            id=QUEUE_ID, type=t.CharacterString, access="r"
        )
        sync_error: Final = ZCLAttributeDef(
            id=SYNC_ERROR_ID, type=t.CharacterString, access="r"
        )

    class ClientCommandDefs(BaseCommandDefs):
        """Kommandoer fra vribryteren."""

        button_action: Final = foundation.ZCLCommandDef(
            id=0x00,
            schema={"button": t.uint8_t, "action": NamronRotaryAction},
        )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._flush_task: asyncio.Task | None = None

    def _queue(self) -> Pending:
        return decode_queue(self.get(QUEUE_ID))

    def _set_queue(self, pending: Pending) -> None:
        super()._update_attribute(QUEUE_ID, t.CharacterString(encode_queue(pending)))

    def _set_sync_error(self, text: str) -> None:
        super()._update_attribute(SYNC_ERROR_ID, t.CharacterString(text))

    @property
    def pending_writes(self) -> dict[int, int]:
        """Innstillinger som venter på at enheten våkner (attributt-ID -> verdi)."""
        return {attr_id: new for attr_id, (new, _old) in self._queue().items()}

    async def write_attributes(
        self,
        attributes: dict[Any, Any],
        manufacturer: int | Any = UNDEFINED,
        **kwargs: Any,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        """Innstillinger legges i kø (se docstring), resten skrives som vanlig."""
        direct: dict[Any, Any] = {}
        expanded: dict[Any, Any] = {}
        for attr, value in attributes.items():
            attr_id = self.find_attribute(attr).id
            if attr_id in KELVIN_TO_MIRED:
                # Husk brukerens Kelvin-verdi, send nærmeste mired til enheten
                kelvin = int(value)
                super()._update_attribute(attr_id, t.uint16_t(kelvin))
                expanded[KELVIN_TO_MIRED[attr_id]] = step_kelvin_to_mired(kelvin)
            else:
                expanded[attr] = value

        pending = self._queue()
        queued = False
        for attr, value in expanded.items():
            attr_def = self.find_attribute(attr)
            if attr_def.id not in QUEUED_ATTR_IDS:
                direct[attr] = value
                continue
            typed = attr_def.type(value)
            # Forrige verdi huskes fra første gang den legges i kø (det enheten faktisk har)
            if attr_def.id in pending:
                old = pending[attr_def.id][1]
            else:
                current = self.get(attr_def.id)
                old = None if current is None else int(current)
            pending[attr_def.id] = (int(typed), old)
            queued = True
            # Optimistisk: HA og appen viser ny verdi med en gang
            self._update_attribute(attr_def.id, typed)
            _LOGGER.debug(
                "[%s] %s=%s i kø til enheten våkner",
                self.endpoint.device.ieee,
                attr_def.name,
                typed,
            )

        if queued:
            self._set_queue(pending)
            self._set_sync_error("")  # ny endring - gammel feil er ikke lenger aktuell

        if direct:
            return await super().write_attributes(direct, manufacturer, **kwargs)
        return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]

    async def read_attributes(
        self,
        attributes: list[Any],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | Any = UNDEFINED,
        **kwargs: Any,
    ) -> Any:
        """Virtuelle attributter besvares lokalt - enheten sover og kjenner dem ikke."""
        virtual = [a for a in attributes if self.find_attribute(a).id in _LOCAL_ATTR_IDS]
        real = [a for a in attributes if a not in virtual]
        success: dict[Any, Any] = {}
        failure: dict[Any, Any] = {}
        if real:
            success, failure = await super().read_attributes(
                real,
                allow_cache=allow_cache,
                only_cache=only_cache,
                manufacturer=manufacturer,
                **kwargs,
            )
        for attr in virtual:
            attr_id = self.find_attribute(attr).id
            value = self.get(attr_id)
            if attr_id in (QUEUE_ID, SYNC_ERROR_ID):
                success[attr] = value if value is not None else t.CharacterString("")
                continue
            if value is None:
                mired = self.get(KELVIN_TO_MIRED[attr_id])
                if mired is not None:
                    value = step_mired_to_kelvin(mired)
                    super()._update_attribute(attr_id, t.uint16_t(value))
            if value is None:
                failure[attr] = foundation.Status.UNSUPPORTED_ATTRIBUTE
            else:
                success[attr] = value
        return success, failure

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        kelvin_id = MIRED_TO_KELVIN.get(attrid)
        if kelvin_id is None or value is None:
            return
        # Behold brukerens Kelvin-verdi hvis den gir samme mired, ellers regn om
        current = self.get(kelvin_id)
        if current is None or step_kelvin_to_mired(current) != int(value):
            super()._update_attribute(kelvin_id, t.uint16_t(step_mired_to_kelvin(int(value))))

    def device_awake(self) -> None:
        """Enheten har sendt noe - send køen nå mens den er våken (én sending om gangen)."""
        if not self._queue() or (
            self._flush_task is not None and not self._flush_task.done()
        ):
            return
        self._flush_task = asyncio.get_running_loop().create_task(
            self._flush_pending()
        )

    async def _flush_pending(self) -> None:
        batch = self._queue()
        payload = {
            attr_id: self.find_attribute(attr_id).type(new)
            for attr_id, (new, _old) in batch.items()
        }
        try:
            result = await super().write_attributes(payload)
        except Exception as exc:  # noqa: BLE001 - enheten sovnet igjen e.l., prøv neste gang
            _LOGGER.debug(
                "[%s] skrivekø ikke levert, prøver igjen: %r", self.endpoint.device.ieee, exc
            )
            return
        records = result[0] if result else []
        rejected = {
            record.attrid: record.status
            for record in records
            if record.status != foundation.Status.SUCCESS and record.attrid is not None
        }

        pending = self._queue()  # kan ha endret seg mens vi sendte
        errors: list[str] = []
        for attr_id, (new, old) in batch.items():
            changed_meanwhile = pending.get(attr_id, (None, None))[0] != new
            if attr_id in rejected:
                status = rejected[attr_id]
                errors.append(
                    f"{QUEUED_SETTINGS[attr_id][1]} ble avvist av enheten "
                    f"({getattr(status, 'name', status)})"
                )
                if not changed_meanwhile:
                    del pending[attr_id]
                    if old is not None:
                        self._update_attribute(attr_id, self.find_attribute(attr_id).type(old))
            elif not changed_meanwhile:
                del pending[attr_id]
        self._set_queue(pending)
        self._set_sync_error("; ".join(errors))
        _LOGGER.debug(
            "[%s] skrivekø levert, avvist: %s", self.endpoint.device.ieee, errors or "ingen"
        )

        if rejected:
            # Hent det enheten faktisk har mens den fortsatt er våken
            try:
                await super().read_attributes(list(rejected))
            except Exception as exc:  # noqa: BLE001
                _LOGGER.debug("[%s] tilbakelesing feilet: %r", self.endpoint.device.ieee, exc)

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


class NamronSleepyRemoteDevice(CustomZigpyDevice):
    """Tømmer skrivekøen og bindingskøen på 0xE004 når enheten sender noe (= den er våken)."""

    def packet_received(self, packet: Any) -> None:
        super().packet_received(packet)
        endpoint = self.endpoints.get(1)
        cluster = endpoint.in_clusters.get(0xE004) if endpoint is not None else None
        if isinstance(cluster, NamronRotaryCluster):
            cluster.device_awake()
        _binding.notify_awake(self)


def _rotation_trigger(command: str, cluster_id: int, step_mode: int) -> dict[str, Any]:
    return {
        COMMAND: command,
        CLUSTER_ID: cluster_id,
        ENDPOINT_ID: 1,
        PARAMS: {"step_mode": step_mode},
    }


_LOCAL_ATTR_IDS: Final = frozenset({*KELVIN_TO_MIRED, QUEUE_ID, SYNC_ERROR_ID})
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
    .zigpy_device_class(NamronSleepyRemoteDevice)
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
namron_rotary = namron_rotary.number(
    _A.color_temp_up_step_k.name, _E004, min_value=STEP_K_RANGE[0], max_value=STEP_K_RANGE[1],
    step=STEP_K_STEP, unit="K", entity_type=EntityType.CONFIG,
    translation_key="namron_color_temp_up_step", fallback_name="Steg fargetemperatur opp",
)
namron_rotary = namron_rotary.number(
    _A.color_temp_down_step_k.name, _E004, min_value=STEP_K_RANGE[0], max_value=STEP_K_RANGE[1],
    step=STEP_K_STEP, unit="K", entity_type=EntityType.CONFIG,
    translation_key="namron_color_temp_down_step", fallback_name="Steg fargetemperatur ned",
)
namron_rotary = namron_rotary.sensor(
    _A.queued_settings.name, _E004, entity_type=EntityType.DIAGNOSTIC,
    attribute_converter=pending_setting_ids,
    translation_key="pending_settings", fallback_name="Venter på enheten",
).sensor(
    _A.sync_error.name, _E004, entity_type=EntityType.DIAGNOSTIC,
    attribute_converter=sync_error_text,
    translation_key="sync_error", fallback_name="Synkfeil",
).sensor(
    _A.binding_state.name, _E004, entity_type=EntityType.DIAGNOSTIC,
    attribute_converter=_binding.bindings_sensor_text,
    translation_key="bindings", fallback_name="Direkte bindinger",
).sensor(
    _A.binding_error.name, _E004, entity_type=EntityType.DIAGNOSTIC,
    attribute_converter=_binding.binding_error_text,
    translation_key="binding_error", fallback_name="Bindingsfeil",
)
namron_rotary.add_to_registry()
