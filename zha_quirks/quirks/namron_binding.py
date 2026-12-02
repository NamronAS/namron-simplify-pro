"""Felles bindingskø for Namron Simplify-brytere (sovende batterienheter).

Ikke en quirk i seg selv: brukes av namron_remote_4512793.py og namron_rotary_4512798.py,
som laster fila via filsti (se `load` nederst i de to filene). ZHA importerer alle .py-filer i
custom quirks-mappa, så denne lastes også alene - den registrerer ingenting.

Hvorfor binding i quirken og ikke via ZHA sin `zha/groups/bind`:
ZHA sender Bind_req, men logger bare utfallet (debug) og svarer «success» til WebSocket-kalleren
uansett (verifisert i zha 2.5.x, `_async_group_binding_operation`). For en sovende bryter vil det
si at appen ville vist en binding som aldri kom fram. Her venter vi på ZDO-svaret og eksponerer
hva bryteren faktisk har bekreftet.

Modell (én Zigbee-gruppe per kanal, styrt av gatewayen):
- Gatewayen skriver ønsket tilstand til den lokale attributten `binding_request` (0xFE20) på
  0xE004, endepunkt 1, f.eks. «1=0x1001;2=0x1002» (kanal/endepunkt = gruppe-ID). Skrivingen
  går aldri på lufta.
- Køen sendes med en gang (bryteren kan være våken, f.eks. rett etter paring) og ellers neste
  gang bryteren sender noe som helst (`packet_received`) - som ved trippeltrykk.
- For hvert endepunkt der ønsket != bekreftet: Unbind_req mot gammel gruppe (NO_ENTRY er OK),
  så Bind_req mot ny gruppe, for hvert cluster i `BINDING_CLUSTER_IDS` som endepunktet har som
  utgående cluster. Status må være SUCCESS.
- Bekreftet tilstand lagres i `binding_state` (0xFE21) etter hvert endepunkt, så delvis
  fremdrift overlever at bryteren sovner midt i. zigpy lagrer quirk-satte verdier i databasen,
  så køen og tilstanden overlever restart av HA.
- Prefiks «!» i forespørselen («!1=0x1001;2=0x1002») tvinger ny binding av alle kanaler:
  kanaler som står som bekreftet med samme gruppe, glemmes først. Brukes når bryteren kan ha mistet bindingene uten at
  quirken vet det - typisk fabrikkreset og ny paring med samme IEEE, der zigpy beholder de
  lagrede attributtene. Bind_req for en binding som allerede finnes, svarer SUCCESS.
- Avviser bryteren en binding (f.eks. TABLE_FULL), lagres den i `binding_failed` (0xFE23) og
  feilteksten i `binding_error` (0xFE22). Den prøves ikke igjen før gatewayen skriver en ny
  forespørsel - ellers ville hvert knappetrykk utløst en ny, dømt ZDO-runde.
- Timeout (bryteren sovnet) er ikke en feil: køen blir liggende til neste gang.

Koordinatorbindingene (som gir zha_event til HA) røres ikke.

Gatewayen leser to diagnostikk-sensorer med reserverte id-er (translation_key): `bindings`
(bekreftet, samme format, ellers «ingen») og `binding_error` (feiltekst, ellers «ingen»).
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Final

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import foundation
from zigpy.zcl.foundation import ZCLAttributeDef
from zigpy.zdo import types as zdo_t

_LOGGER = logging.getLogger(__name__)

BINDING_REQUEST_ID: Final = 0xFE20
BINDING_STATE_ID: Final = 0xFE21
BINDING_ERROR_ID: Final = 0xFE22
BINDING_FAILED_ID: Final = 0xFE23
BINDING_ATTR_IDS: Final = frozenset(
    {BINDING_REQUEST_ID, BINDING_STATE_ID, BINDING_ERROR_ID, BINDING_FAILED_ID}
)

ON_OFF: Final = 0x0006
LEVEL: Final = 0x0008
COLOR: Final = 0x0300

NO_VALUE: Final = "ingen"
FORCE_PREFIX: Final = "!"
_MAX_GROUP_ID: Final = 0xFFF7
_OK_UNBIND: Final = frozenset({zdo_t.Status.SUCCESS, zdo_t.Status.NO_ENTRY})

Bindings = dict[int, int]  # endepunkt -> gruppe-ID


class BindingRejected(Exception):
    """Bryteren svarte, men avviste (status != SUCCESS)."""

    def __init__(self, status: Any) -> None:
        super().__init__(getattr(status, "name", str(status)))
        self.status = status


def encode_bindings(bindings: Bindings) -> str:
    """{1: 0x1001} -> «1=0x1001». Endepunkter uten gruppe (0) tas ikke med."""
    return ";".join(
        f"{ep}=0x{group:04X}" for ep, group in sorted(bindings.items()) if group
    )


def decode_bindings(raw: Any) -> Bindings:
    """Tekst fra `encode_bindings` (desimal eller 0x-hex) -> dict. Ugyldige deler hoppes over."""
    bindings: Bindings = {}
    for part in str(raw or "").split(";"):
        try:
            ep_text, group_text = part.split("=", 1)
            ep, group = int(ep_text.strip()), int(group_text.strip(), 0)
        except ValueError:
            continue
        if 1 <= ep <= 240 and 0 <= group <= _MAX_GROUP_ID:
            bindings[ep] = group
    return {ep: group for ep, group in bindings.items() if group}


def parse_request(raw: Any) -> tuple[bool, Bindings]:
    """Forespørsel fra gatewayen. Prefiks «!» = tving ny binding av alt (se `write_attributes`)."""
    text = str(raw or "").strip()
    force = text.startswith(FORCE_PREFIX)
    return force, decode_bindings(text[len(FORCE_PREFIX):] if force else text)


def bindings_sensor_text(raw: Any) -> str:
    """Sensorverdi for `bindings`."""
    return encode_bindings(decode_bindings(raw)) or NO_VALUE


def binding_error_text(raw: Any) -> str:
    """Sensorverdi for `binding_error`."""
    return str(raw) if raw else NO_VALUE


class BindingAttributeDefs(foundation.BaseAttributeDefs):
    """Lokale attributter (sendes aldri på lufta). Arves av 0xE004-clusterets AttributeDefs."""

    binding_request: Final = ZCLAttributeDef(
        id=BINDING_REQUEST_ID, type=t.CharacterString, access="rw"
    )
    binding_state: Final = ZCLAttributeDef(
        id=BINDING_STATE_ID, type=t.CharacterString, access="r"
    )
    binding_error: Final = ZCLAttributeDef(
        id=BINDING_ERROR_ID, type=t.CharacterString, access="r"
    )
    binding_failed: Final = ZCLAttributeDef(
        id=BINDING_FAILED_ID, type=t.CharacterString, access="r"
    )


class BindingQueueMixin:
    """Mixin for 0xE004-clusteret (endepunkt 1). Settes foran CustomCluster i arverekkefølgen.

    `BINDING_CLUSTER_IDS`: clustrene som bindes per kanal (bare de endepunktet faktisk har som
    utgående cluster tas med).
    """

    BINDING_CLUSTER_IDS: tuple[int, ...] = (ON_OFF, LEVEL)

    _binding_task: asyncio.Task | None = None
    _binding_rerun: bool = False

    # -- lokale attributter -------------------------------------------------

    def _binding_attr(self, attr_id: int) -> Bindings:
        return decode_bindings(self.get(attr_id))  # type: ignore[attr-defined]

    def _set_binding_attr(self, attr_id: int, value: str) -> None:
        # Direkte på CustomCluster sin cache - ikke via quirkens egne _update_attribute-hooks
        super()._update_attribute(attr_id, t.CharacterString(value))  # type: ignore[misc]

    @property
    def pending_bindings(self) -> Bindings:
        """Endepunkter der ønsket != bekreftet og som ikke er avvist (endepunkt -> ønsket)."""
        desired = self._binding_attr(BINDING_REQUEST_ID)
        confirmed = self._binding_attr(BINDING_STATE_ID)
        failed = self._binding_attr(BINDING_FAILED_ID)
        return {
            ep: desired.get(ep, 0)
            for ep in sorted(set(desired) | set(confirmed))
            if desired.get(ep, 0) != confirmed.get(ep, 0)
            and failed.get(ep) != desired.get(ep, 0)
        }

    # -- zigpy-overstyringer --------------------------------------------------

    async def write_attributes(
        self,
        attributes: dict[Any, Any],
        manufacturer: int | Any = UNDEFINED,
        **kwargs: Any,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        """`binding_request` lagres lokalt og køen startes; resten skrives som vanlig."""
        rest: dict[Any, Any] = {}
        request: Any = None
        for attr, value in attributes.items():
            if self.find_attribute(attr).id == BINDING_REQUEST_ID:  # type: ignore[attr-defined]
                request = value
            else:
                rest[attr] = value

        if request is not None:
            force, desired = parse_request(request)
            self._set_binding_attr(BINDING_REQUEST_ID, encode_bindings(desired))
            # Ny forespørsel: gamle avvisninger og feil gjelder ikke lenger
            self._set_binding_attr(BINDING_FAILED_ID, "")
            self._set_binding_attr(BINDING_ERROR_ID, "")
            if force:
                # Bryteren kan ha mistet bindingene (fabrikkreset + ny paring med samme IEEE).
                # Kanaler vi tror allerede er bundet riktig, glemmes og bindes på nytt; andre
                # avvik går som vanlig (avbinding av gammel gruppe først).
                confirmed = self._binding_attr(BINDING_STATE_ID)
                kept = {ep: g for ep, g in confirmed.items() if desired.get(ep) != g}
                self._set_binding_attr(BINDING_STATE_ID, encode_bindings(kept))
            _LOGGER.debug(
                "[%s] bindingsforespørsel%s: %s",
                self.endpoint.device.ieee,  # type: ignore[attr-defined]
                " (tvunget)" if force else "",
                encode_bindings(desired) or NO_VALUE,
            )
            self.binding_device_awake()

        if rest:
            return await super().write_attributes(rest, manufacturer, **kwargs)  # type: ignore[misc]
        return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]

    async def read_attributes(
        self,
        attributes: list[Any],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | Any = UNDEFINED,
        **kwargs: Any,
    ) -> Any:
        """Bindingsattributtene besvares lokalt - bryteren kjenner dem ikke."""
        local = [
            a
            for a in attributes
            if self.find_attribute(a).id in BINDING_ATTR_IDS  # type: ignore[attr-defined]
        ]
        rest = [a for a in attributes if a not in local]
        success: dict[Any, Any] = {}
        failure: dict[Any, Any] = {}
        if rest:
            success, failure = await super().read_attributes(  # type: ignore[misc]
                rest,
                allow_cache=allow_cache,
                only_cache=only_cache,
                manufacturer=manufacturer,
                **kwargs,
            )
        for attr in local:
            value = self.get(self.find_attribute(attr).id)  # type: ignore[attr-defined]
            success[attr] = value if value is not None else t.CharacterString("")
        return success, failure

    # -- køen -----------------------------------------------------------------

    def binding_device_awake(self) -> None:
        """Bryteren har sendt noe (eller ny forespørsel) - send køen nå, én runde om gangen.

        Kommer det en pakke mens en runde pågår (typisk: forrige forsøk venter på timeout mens
        brukeren trippeltrykker), kjøres en ny runde rett etter, ellers ville vekkingen gått tapt.
        """
        if not self.pending_bindings:
            return
        if self._binding_task is not None and not self._binding_task.done():
            self._binding_rerun = True
            return
        self._binding_rerun = False
        self._binding_task = asyncio.get_running_loop().create_task(self._flush_bindings())

    async def _flush_bindings(self) -> None:
        while True:
            delivered = await self._flush_bindings_once()
            if not (self._binding_rerun or delivered) or not self.pending_bindings:
                return
            self._binding_rerun = False

    async def _flush_bindings_once(self) -> bool:
        """Én runde. Returnerer True hvis alt som ventet ble behandlet (forespørselen kan ha
        endret seg i mellomtiden - da kjøres en ny runde), False hvis bryteren ikke svarte."""
        device = self.endpoint.device  # type: ignore[attr-defined]
        errors: list[str] = [
            e for e in str(self.get(BINDING_ERROR_ID) or "").split("; ") if e  # type: ignore[attr-defined]
        ]
        for ep, want in self.pending_bindings.items():
            confirmed = self._binding_attr(BINDING_STATE_ID)
            have = confirmed.get(ep, 0)
            endpoint = device.endpoints.get(ep)
            clusters = (
                [c for c in self.BINDING_CLUSTER_IDS if c in endpoint.out_clusters]
                if endpoint is not None and ep != 0
                else []
            )
            try:
                if not clusters:
                    raise BindingRejected("kanalen finnes ikke på bryteren")
                if have:
                    for cluster_id in clusters:
                        await self._zdo_binding(zdo_t.ZDOCmd.Unbind_req, ep, cluster_id, have)
                    confirmed.pop(ep, None)
                    self._set_binding_attr(BINDING_STATE_ID, encode_bindings(confirmed))
                if want:
                    for cluster_id in clusters:
                        await self._zdo_binding(zdo_t.ZDOCmd.Bind_req, ep, cluster_id, want)
                    confirmed[ep] = want
                    self._set_binding_attr(BINDING_STATE_ID, encode_bindings(confirmed))
            except BindingRejected as exc:
                if not want:
                    # Avvist fjerning: regn bindingen som borte (ellers evig ny runde per trykk)
                    confirmed.pop(ep, None)
                    self._set_binding_attr(BINDING_STATE_ID, encode_bindings(confirmed))
                    _LOGGER.warning("[%s] fjerning avvist, kanal %s: %s", device.ieee, ep, exc)
                    continue
                failed = self._binding_attr(BINDING_FAILED_ID)
                failed[ep] = want
                self._set_binding_attr(BINDING_FAILED_ID, encode_bindings(failed))
                errors.append(f"Kanal {ep}: bryteren avviste bindingen ({exc})")
                self._set_binding_attr(BINDING_ERROR_ID, "; ".join(errors))
                _LOGGER.warning("[%s] binding avvist, kanal %s: %s", device.ieee, ep, exc)
            except Exception as exc:  # noqa: BLE001 - sovnet igjen e.l., prøv neste gang
                _LOGGER.debug(
                    "[%s] bindingskø ikke levert (kanal %s), prøver igjen: %r",
                    device.ieee,
                    ep,
                    exc,
                )
                return False
        _LOGGER.debug(
            "[%s] bindingskø levert, bekreftet: %s",
            device.ieee,
            self.get(BINDING_STATE_ID) or NO_VALUE,  # type: ignore[attr-defined]
        )
        return True

    async def _zdo_binding(
        self, command: zdo_t.ZDOCmd, ep: int, cluster_id: int, group_id: int
    ) -> None:
        device = self.endpoint.device  # type: ignore[attr-defined]
        destination = zdo_t.MultiAddress()
        destination.addrmode = t.uint8_t(0x01)  # gruppeadresse
        destination.nwk = t.uint16_t(group_id)
        result = await device.zdo.request(command, device.ieee, ep, cluster_id, destination)
        status = result[0] if isinstance(result, (list, tuple)) and result else result
        accepted = _OK_UNBIND if command == zdo_t.ZDOCmd.Unbind_req else {zdo_t.Status.SUCCESS}
        if status not in accepted:
            raise BindingRejected(status)


def notify_awake(device: Any) -> None:
    """Kalles fra quirkens `packet_received`: start bindingskøen på 0xE004/endepunkt 1."""
    endpoint = device.endpoints.get(1)
    cluster = endpoint.in_clusters.get(0xE004) if endpoint is not None else None
    hook = getattr(cluster, "binding_device_awake", None)
    if hook is not None:
        hook()
