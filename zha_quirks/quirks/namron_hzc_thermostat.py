"""Namron HZC-termostater: Edge og Zigbee termostat 16A.

| Produkt | Varenr. | Firmware | Homey-driver |
|---|---|---|---|
| Edge termostat | 4512783/84, 4566702/03 | T11-ZG | `drivers/451278x` |
| Zigbee termostat 16A | 4512758/59 | T7E-ZG / T5-ZG | `drivers/451275_X` |

Samme leverandør (HZC) og samme attributtrom (0x80xx) som Simplify Termostat 16A (T500,
`namron_thermostat_4512795.py`). Kilde er Homey-driverne (Namron sin offisielle driver),
for T7E også HZC sitt protokolldokument `drivers/451275_X/cluster.md`. Ingen testenhet
(2026-12-04). Forskjellene på T7E står nederst.

Quirken oversetter tre ting ZHA ellers ville tolket feil:

1. Av/på går via On/Off-clusteret (0x0006), ikke via System Mode, som på T500. Quirken
   eksponerer en virtuell `system_mode` (Av/Varme) som speiler og styrer On/Off, så
   klimakortet får riktig av/på. Enhetens egen System Mode (varme/kjøling) røres ikke.
2. Effektregulator: termostatene har ingen egen styremodus-attributt. Regulatormodus er
   sensormodus P (0x8004 = 6). Quirken lager en virtuell `control_mode`
   (Termostat/Effektregulator) med samme translation_key som T500, så API Gateway viser
   %-velgeren (`regulator_level`) uten endringer.
   - Til Effektregulator: 0x8004 = P og 0x8007 = 6 (som Homey).
   - Til Termostat: 0x8004 = siste sensormodus som ikke var P (ellers Luft) og 0x8007 = 0.
3. ECO: leses fra bit 2 i Programming Operation Mode (0x0025), men settes med den
   produsentspesifikke kommandoen 0x08 (setEco). Virtuell `eco_mode` gjør det til en bryter.

Ellers: åpent vindu (0x8000/0x8002), frostvakt (0x8001), feil (0x8006), barnesikring,
bakgrunnslys (0x8005), skjerm på-tid (0x8029), maks varmetemperatur (0x8025, 0,1 °C) og
tidssynk som på T500 (lokal tid i 0x800B når enheten ber om det via 0x800A).

Kun varme: Control Sequence er låst til Heating Only. Kjølemodus (enhetens System Mode
= Cool) støttes ikke i appen.

Utelatt med vilje: ukeprogram/programmodus, ferie, nedtelling og Fahrenheit-attributtene.

TODO (verifiser på enhet):
- At 0x80xx skal sendes uten produsentkode (Homey bruker ingen; verifisert slik på T500).
- At bytte til/fra effektregulator rapporteres (Homey ber om rapportering på 0x8004).
- 0x8007 (`regulator`): Homey skriver 6/0 sammen med sensormodus. Betydningen er ukjent.

T7E-ZG (4512758/59) - forskjeller fra Edge:
- Effektregulator-nivå leses fra PI Heating Demand (0x0008) og er SKRIVEBESKYTTET. Skriving
  godtas av enheten, men har ingen effekt (fw 1.08, åpen sak hos HZC:
  `drivers/451275_X/HZC_regulator_percentage_report.md`). Appen viser nivået, men kan ikke
  endre det. Det settes på termostaten.
- 0x8007 er «varmeminutter» for regulatoren (1-30, 0 = av). Til Effektregulator skrives
  sensormodus P og siste kjente minutter (ellers 30), til Termostat 0 (som Homey).
- Varmer/hviler: enheten har ikke Running State (0x0029), men Running Mode (0x001E) er
  0x04 når den varmer og 0x10 når den hviler. Oversettes til Running State.
- Ikke støttet: tidssynk, effektnivå 0x801D, maks varmetemp, skjerm på-tid.
  Bakgrunnslys i hvile (0x8005, 10-100 %) og bakgrunnslys av/på (0x8009) finnes.
- Følermodus har i tillegg FP (5).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any, Final

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import LevelControl, OnOff
from zigpy.zcl.clusters.hvac import (
    ControlSequenceOfOperation,
    ProgrammingOperationMode,
    RunningState,
    SystemMode,
    Thermostat,
    UserInterface,
)
from zigpy.zcl.clusters.smartenergy import Metering
from zigpy.zcl.foundation import ZCLAttributeDef, ZCLCommandDef

from zhaquirks.builder import (
    PERCENTAGE,
    UnitOfTime,
    BinarySensorDeviceClass,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfTemperature,
)
from zhaquirks.clusters import CustomCluster

_LOGGER = logging.getLogger(__name__)

EDGE_MANUFACTURERS: Final = ("Namron AS", "Namron", "HZC", "Shyugj")
EDGE_MODELS: Final = ("4512783", "4512784", "4566702", "4566703", "T11_ZG")

TIME_SYNC_EPOCH: Final = datetime(1970, 1, 1)
TIME_SYNC_DAILY_AT: Final = (3, 5)
TIME_SYNC_MIN_INTERVAL: Final = 60

# --- Virtuelle attributt-ID-er (lokale, sendes aldri på lufta) ---
VIRTUAL_SYSTEM_MODE_ID: Final = 0xFE1C
VIRTUAL_CONTROL_MODE_ID: Final = 0xFE41
VIRTUAL_ECO_ID: Final = 0xFE25
TIME_SYNC_TRIGGER_ID: Final = 0xFE53
VIRTUAL_IDS: Final = frozenset(
    {VIRTUAL_SYSTEM_MODE_ID, VIRTUAL_CONTROL_MODE_ID, VIRTUAL_ECO_ID, TIME_SYNC_TRIGGER_ID}
)

SENSOR_MODE_ID: Final = 0x8004
REGULATOR_ID: Final = 0x8007
PROGRAM_OPER_MODE_ID: Final = Thermostat.AttributeDefs.programing_oper_mode.id
# Verdier Homey skriver til 0x8007 sammen med sensormodus (Edge)
REGULATOR_ON: Final = 6
REGULATOR_OFF: Final = 0


class EdgeSensorMode(t.enum8):
    """Følermodus (0x8004). P (6) = effektregulator, styres via Styremodus."""

    Luft = 0x00
    Gulv = 0x01
    Luft_og_gulv = 0x02
    Ekstern = 0x03
    Ekstern_og_gulv = 0x04


SENSOR_MODE_POWER_REGULATOR: Final = 0x06


class EdgeControlMode(t.enum8):
    """Termostat eller effektregulator (samme navn som T500 - API Gateway leser dem)."""

    Termostat = 0x00
    Effektregulator = 0x01


class EdgeScreenOnTime(t.enum8):
    """Skjerm på-tid (0x8029)."""

    Permanent = 0x00
    Sek_10 = 0x01
    Sek_30 = 0x02
    Sek_60 = 0x03


class EdgeFault(t.bitmap8):
    """Feilkoder (ER0-ER7)."""

    ER0 = 0x01
    ER1 = 0x02
    ER2 = 0x04
    ER3 = 0x08
    ER4 = 0x10
    ER5 = 0x20
    ER6 = 0x40
    ER7 = 0x80


def _hzc(attr_id: int, attr_type: Any, access: str = "rwp") -> ZCLAttributeDef:
    """HZC-attributt. Sendes uten produsentkode (som Homey, og verifisert på T500)."""
    return ZCLAttributeDef(
        id=attr_id, type=attr_type, access=access, is_manufacturer_specific=False
    )


def _virtual(attr_id: int, attr_type: Any) -> ZCLAttributeDef:
    return ZCLAttributeDef(id=attr_id, type=attr_type, access="rw")


def local_timestamp(now: datetime | None = None) -> int:
    """Sekunder siden 1970-01-01 i lokal tid (Unix-tid + UTC-offset, som Homey)."""
    now = (now or datetime.now()).astimezone()
    return int((now.replace(tzinfo=None) - TIME_SYNC_EPOCH).total_seconds())


def has_fault(value: Any) -> bool | None:
    if value is None:
        return None
    return int(value) != 0


def _status(rsp: Any) -> Any:
    status = getattr(rsp, "status", None)
    if status is None and isinstance(rsp, (list, tuple)) and len(rsp) > 1:
        status = rsp[1]
    return status


class EdgeThermostatCluster(CustomCluster, Thermostat):
    """Thermostat-cluster med HZC-attributter og virtuelle av/på, styremodus og ECO."""

    _CONSTANT_ATTRIBUTES = {
        Thermostat.AttributeDefs.ctrl_sequence_of_oper.id: (
            ControlSequenceOfOperation.Heating_Only
        ),
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        """Standard + HZC-attributter."""

        # Enhetens egen System Mode (varme/kjøling) - ZHA sin system_mode er virtuell
        device_system_mode: Final = ZCLAttributeDef(
            id=0x001C, type=SystemMode, access="rwp"
        )

        window_detection: Final = _hzc(0x8000, t.Bool)
        frost_protection: Final = _hzc(0x8001, t.Bool)
        window_open: Final = _hzc(0x8002, t.Bool, access="rp")
        sensor_mode: Final = _hzc(SENSOR_MODE_ID, EdgeSensorMode)
        backlight: Final = _hzc(0x8005, t.uint8_t)
        fault: Final = _hzc(0x8006, EdgeFault, access="rp")
        regulator: Final = _hzc(REGULATOR_ID, t.uint8_t)
        time_sync_flag: Final = _hzc(0x800A, t.Bool)
        time_sync_value: Final = _hzc(0x800B, t.uint32_t)
        regulator_percentage: Final = _hzc(0x801D, t.int16s)
        auto_time: Final = _hzc(0x8022, t.Bool)
        max_heat_temp: Final = _hzc(0x8025, t.int16s)  # 0,1 °C
        screen_on_time: Final = _hzc(0x8029, EdgeScreenOnTime)

        # --- Virtuelle (lokale) ---
        system_mode: Final = _virtual(VIRTUAL_SYSTEM_MODE_ID, SystemMode)
        control_mode: Final = _virtual(VIRTUAL_CONTROL_MODE_ID, EdgeControlMode)
        eco_mode: Final = _virtual(VIRTUAL_ECO_ID, t.Bool)
        time_sync_trigger: Final = _virtual(TIME_SYNC_TRIGGER_ID, t.uint8_t)

    # Reell attributt-ID -> attributt enheten faktisk rapporterer (se T7E)
    _REPORTING_REMAP: dict[int, int] = {}

    class ServerCommandDefs(Thermostat.ServerCommandDefs):
        set_eco: Final = ZCLCommandDef(
            id=0x08,
            schema={"eco_mode": t.Bool},
            is_manufacturer_specific=False,
        )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._last_time_sync: float | None = None
        self._time_sync_handle: asyncio.TimerHandle | None = None
        self._last_sensor_mode: int | None = None

    # --- Hjelpere -----------------------------------------------------------------

    @property
    def _on_off_cluster(self) -> OnOff | None:
        return self.endpoint.in_clusters.get(OnOff.cluster_id)

    def _virtual_id(self, attr: Any) -> int | None:
        try:
            attr_id = self.find_attribute(attr).id
        except KeyError:
            return None
        return attr_id if attr_id in VIRTUAL_IDS else None

    def _attr_id(self, name: str) -> int | None:
        """ID for en attributt som ikke alle modellene har (None hvis fjernet)."""
        attr_def = getattr(self.AttributeDefs, name, None)
        return None if attr_def is None else attr_def.id

    def _regulator_on_value(self) -> int:
        return REGULATOR_ON

    def _regulator_off_value(self) -> int:
        return REGULATOR_OFF

    def _set_local(self, attr_id: int, value: Any) -> None:
        """Oppdater en virtuell attributt i cachen (gir AttributeUpdatedEvent)."""
        super()._update_attribute(attr_id, value)

    def update_system_mode_from_on_off(self, on: bool) -> None:
        """Kalles av On/Off-clusteret når enheten slås av/på."""
        self._set_local(VIRTUAL_SYSTEM_MODE_ID, SystemMode.Heat if on else SystemMode.Off)

    def _sensor_mode_changed(self, value: Any) -> None:
        raw = int(value)
        if raw == SENSOR_MODE_POWER_REGULATOR:
            self._set_local(VIRTUAL_CONTROL_MODE_ID, EdgeControlMode.Effektregulator)
        else:
            self._last_sensor_mode = raw
            self._set_local(VIRTUAL_CONTROL_MODE_ID, EdgeControlMode.Termostat)

    # --- Innkommende verdier ------------------------------------------------------

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        from_device = attrid in self._quirk_attribute_updates
        super()._update_attribute(attrid, value)
        if value is None:
            return
        if attrid == SENSOR_MODE_ID:
            self._sensor_mode_changed(value)
        elif attrid == PROGRAM_OPER_MODE_ID:
            eco = bool(int(value) & ProgrammingOperationMode.Economy_mode)
            self._set_local(VIRTUAL_ECO_ID, t.Bool(eco))
        elif from_device and attrid == self._attr_id("auto_time") and value:
            self._request_time_sync("automatisk tid på")
        elif from_device and attrid == self._attr_id("time_sync_flag") and value:
            self._request_time_sync("enheten ba om tid")

    # --- Lesing -------------------------------------------------------------------

    async def read_attributes(
        self,
        attributes: list[int | str | ZCLAttributeDef],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> Any:
        """Virtuelle attributter besvares fra kildeattributtene."""
        virtual = [(a, vid) for a in attributes if (vid := self._virtual_id(a))]
        real = [a for a in attributes if self._virtual_id(a) is None]

        sources = {
            VIRTUAL_CONTROL_MODE_ID: SENSOR_MODE_ID,
            VIRTUAL_ECO_ID: PROGRAM_OPER_MODE_ID,
        }
        real_ids = {self.find_attribute(a).id for a in real}
        extra = [
            self.find_attribute(src).name
            for vid, src in sources.items()
            if any(v == vid for _, v in virtual) and src not in real_ids
        ]

        success: dict[Any, Any] = {}
        failure: dict[Any, Any] = {}
        if real or extra:
            success, failure = await super().read_attributes(
                real + extra,
                allow_cache=allow_cache,
                only_cache=only_cache,
                manufacturer=manufacturer,
                **kwargs,
            )
            for name in extra:
                success.pop(name, None)
                failure.pop(name, None)

        for attr, vid in virtual:
            value = await self._read_virtual(vid, allow_cache, only_cache)
            if value is None:
                failure[attr] = foundation.Status.FAILURE
            else:
                success[attr] = value
        return success, failure

    async def _read_virtual(self, vid: int, allow_cache: bool, only_cache: bool) -> Any:
        if vid == VIRTUAL_SYSTEM_MODE_ID:
            on_off = self._on_off_cluster
            if on_off is None:
                return None
            on_success, _ = await on_off.read_attributes(
                [OnOff.AttributeDefs.on_off.name],
                allow_cache=allow_cache,
                only_cache=only_cache,
            )
            on_value = on_success.get(OnOff.AttributeDefs.on_off.name)
            if on_value is None:
                return None
            return SystemMode.Heat if on_value else SystemMode.Off
        if vid == TIME_SYNC_TRIGGER_ID:
            return t.uint8_t(0)
        # Styremodus og ECO er oppdatert fra kilden i _update_attribute
        return self.get(vid)

    # --- Skriving -----------------------------------------------------------------

    async def write_attributes(
        self,
        attributes: dict[Any, Any],
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        records: list[foundation.WriteAttributesStatusRecord] = []
        remaining: dict[Any, Any] = {}

        for attr, value in attributes.items():
            vid = self._virtual_id(attr)
            if vid is None:
                remaining[attr] = value
            elif vid == VIRTUAL_SYSTEM_MODE_ID:
                records.append(await self._write_system_mode(SystemMode(value)))
            elif vid == VIRTUAL_CONTROL_MODE_ID:
                records.append(await self._write_control_mode(EdgeControlMode(value)))
            elif vid == VIRTUAL_ECO_ID:
                records.append(await self._write_eco(bool(value)))
            else:  # TIME_SYNC_TRIGGER_ID
                records.append(await self.sync_time())

        if remaining:
            result = await super().write_attributes(
                remaining, manufacturer=manufacturer, **kwargs
            )
            records.extend(result[0])
            if all(r.status == foundation.Status.SUCCESS for r in result[0]):
                for attr, value in remaining.items():
                    attr_id = self.find_attribute(attr).id
                    if attr_id == SENSOR_MODE_ID:
                        # zigpy oppdaterer cachen direkte ved skriving
                        self._sensor_mode_changed(value)
                    elif attr_id == self._attr_id("auto_time") and value:
                        await self.sync_time()

        failed = [r for r in records if r.status != foundation.Status.SUCCESS]
        if not failed:
            return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
        return [failed]

    async def _write_system_mode(
        self, mode: SystemMode
    ) -> foundation.WriteAttributesStatusRecord:
        if mode not in (SystemMode.Off, SystemMode.Heat):
            return foundation.WriteAttributesStatusRecord(
                foundation.Status.INVALID_VALUE, VIRTUAL_SYSTEM_MODE_ID
            )
        on_off = self._on_off_cluster
        if on_off is None:
            return foundation.WriteAttributesStatusRecord(
                foundation.Status.UNSUPPORTED_ATTRIBUTE, VIRTUAL_SYSTEM_MODE_ID
            )
        rsp = await (on_off.on() if mode == SystemMode.Heat else on_off.off())
        if _status(rsp) != foundation.Status.SUCCESS:
            return foundation.WriteAttributesStatusRecord(
                foundation.Status.FAILURE, VIRTUAL_SYSTEM_MODE_ID
            )
        on_off._update_attribute(OnOff.AttributeDefs.on_off.id, mode == SystemMode.Heat)
        return foundation.WriteAttributesStatusRecord(
            foundation.Status.SUCCESS, VIRTUAL_SYSTEM_MODE_ID
        )

    async def _write_control_mode(
        self, mode: EdgeControlMode
    ) -> foundation.WriteAttributesStatusRecord:
        A = self.AttributeDefs
        if mode == EdgeControlMode.Effektregulator:
            payload = {
                A.sensor_mode.name: SENSOR_MODE_POWER_REGULATOR,
                A.regulator.name: self._regulator_on_value(),
            }
        else:
            previous = self._last_sensor_mode
            payload = {
                A.sensor_mode.name: EdgeSensorMode.Luft if previous is None else previous,
                A.regulator.name: self._regulator_off_value(),
            }
        result = await super().write_attributes(payload)
        status = result[0][0].status
        if status == foundation.Status.SUCCESS:
            self._sensor_mode_changed(payload[A.sensor_mode.name])
        return foundation.WriteAttributesStatusRecord(status, VIRTUAL_CONTROL_MODE_ID)

    async def _write_eco(self, on: bool) -> foundation.WriteAttributesStatusRecord:
        rsp = await self.set_eco(eco_mode=on)
        if _status(rsp) != foundation.Status.SUCCESS:
            return foundation.WriteAttributesStatusRecord(
                foundation.Status.FAILURE, VIRTUAL_ECO_ID
            )
        self._set_local(VIRTUAL_ECO_ID, t.Bool(on))
        return foundation.WriteAttributesStatusRecord(
            foundation.Status.SUCCESS, VIRTUAL_ECO_ID
        )

    # --- Tidssynk -----------------------------------------------------------------

    def _request_time_sync(self, reason: str) -> None:
        if (
            self._last_time_sync is not None
            and time.monotonic() - self._last_time_sync < TIME_SYNC_MIN_INTERVAL
        ):
            return
        _LOGGER.debug("[%s] tidssynk: %s", self.endpoint.device.ieee, reason)
        self.create_catching_task(self.sync_time())

    async def sync_time(self) -> foundation.WriteAttributesStatusRecord:
        """Skriv lokal tid til 0x800B (som Homey)."""
        self._last_time_sync = time.monotonic()
        try:
            result = await super().write_attributes(
                {self.AttributeDefs.time_sync_value.name: local_timestamp()}
            )
            status = result[0][0].status
        finally:
            self._schedule_daily_time_sync()
        return foundation.WriteAttributesStatusRecord(status, TIME_SYNC_TRIGGER_ID)

    def _schedule_daily_time_sync(self) -> None:
        if self._time_sync_handle is not None:
            self._time_sync_handle.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        now = datetime.now().astimezone()
        hour, minute = TIME_SYNC_DAILY_AT
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        self._time_sync_handle = loop.call_later(
            (target - now).total_seconds(), self._daily_time_sync
        )

    def _daily_time_sync(self) -> None:
        self._time_sync_handle = None
        if self._attr_id("auto_time") is not None and self.get("auto_time"):
            self.create_catching_task(self.sync_time())

    # --- Rapportering / konfigurasjon --------------------------------------------

    async def configure_reporting_multiple(
        self, config: dict[ZCLAttributeDef, Any], *args, **kwargs
    ) -> dict[ZCLAttributeDef, foundation.Status]:
        """Virtuelle (og omdirigerte) attributter rapporteres via kildene sine."""
        sources = {
            VIRTUAL_CONTROL_MODE_ID: SENSOR_MODE_ID,
            VIRTUAL_ECO_ID: PROGRAM_OPER_MODE_ID,
            **self._REPORTING_REMAP,
        }
        handled: list[ZCLAttributeDef] = []
        remaining: dict[ZCLAttributeDef, Any] = {}
        for attr_def, cfg in config.items():
            vid = self._virtual_id(attr_def)
            if vid is None and attr_def.id in self._REPORTING_REMAP:
                vid = attr_def.id
            if vid is None:
                remaining[attr_def] = cfg
                continue
            handled.append(attr_def)
            if vid in sources:
                remaining.setdefault(self.find_attribute(sources[vid]), cfg)

        result: dict[ZCLAttributeDef, foundation.Status] = {}
        if remaining:
            result.update(
                await super().configure_reporting_multiple(remaining, *args, **kwargs)
            )
        out = {a: s for a, s in result.items() if a in config}
        for attr_def in handled:
            out.setdefault(attr_def, foundation.Status.SUCCESS)
        return out

    async def apply_custom_configuration(self, *args, **kwargs) -> None:
        """Les HZC-attributtene og bind/rapporter On/Off (av/på-tilstanden bor der)."""
        names = [
            attr_def.name
            for attr_def in self.attributes.values()
            if attr_def.id not in VIRTUAL_IDS
            and (attr_def.id >= 0x8000 or attr_def.id == PROGRAM_OPER_MODE_ID)
            and foundation.ZCLAttributeAccess.Read in attr_def.access
        ]
        try:
            await self.read_attributes(names)
        except Exception:  # noqa: BLE001 - konfigurering skal ikke stoppe på dette
            _LOGGER.warning(
                "[%s] Kunne ikke lese Edge-attributter",
                self.endpoint.device.ieee,
                exc_info=True,
            )
        on_off = self._on_off_cluster
        if on_off is None:
            return
        await on_off.bind()
        await on_off.configure_reporting(
            OnOff.AttributeDefs.on_off.id,
            min_interval=0,
            max_interval=900,
            reportable_change=1,
        )


class EdgeOnOffCluster(CustomCluster, OnOff):
    """On/Off: speiler tilstanden til termostatens virtuelle system_mode."""

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if attrid != OnOff.AttributeDefs.on_off.id or value is None:
            return
        thermostat = self.endpoint.in_clusters.get(Thermostat.cluster_id)
        if isinstance(thermostat, EdgeThermostatCluster):
            thermostat.update_system_mode_from_on_off(bool(value))


class EdgeUserInterfaceCluster(CustomCluster, UserInterface):
    """Keypad Lockout brukes som barnesikring: 0 = av, 1 = på (Homey)."""


# --------------------------------------------------------------------------------------
# Quirk
# --------------------------------------------------------------------------------------

# --------------------------------------------------------------------------------------
# T7E-ZG / T5-ZG (Zigbee termostat 16A, 4512758/59)
# --------------------------------------------------------------------------------------

T7E_MANUFACTURERS: Final = ("HZC", "Namron AS")
T7E_MODELS: Final = ("4512758", "4512759", "T7E-ZG", "T5-ZG", "T5_ZG")

RUNNING_MODE_ID: Final = Thermostat.AttributeDefs.running_mode.id
RUNNING_MODE_HEAT: Final = 0x04
# 0x8007 på T7E: regulatorens varmeminutter (Homey: 0 = av, 1-30)
T7E_REGULATOR_MINUTES: Final = (1, 30)
T7E_REGULATOR_DEFAULT: Final = 30


class T7ESensorMode(t.enum8):
    """Følermodus (0x8004) på T7E - som Edge, pluss FP (5)."""

    Luft = 0x00
    Gulv = 0x01
    Luft_og_gulv = 0x02
    Ekstern = 0x03
    Ekstern_og_gulv = 0x04
    FP = 0x05


def _valid_minutes(value: Any) -> int | None:
    if value is None:
        return None
    lo, hi = T7E_REGULATOR_MINUTES
    return int(value) if lo <= int(value) <= hi else None


class T7EThermostatCluster(EdgeThermostatCluster):
    """T7E: som Edge, men uten tidssynk/0x801D, og med driftsstatus fra Running Mode."""

    _REPORTING_REMAP = {Thermostat.AttributeDefs.running_state.id: RUNNING_MODE_ID}

    class AttributeDefs(EdgeThermostatCluster.AttributeDefs):
        sensor_mode: Final = _hzc(SENSOR_MODE_ID, T7ESensorMode)
        backlight_switch: Final = _hzc(0x8009, t.Bool)
        # Finnes ikke på T7E (cluster.md)
        time_sync_flag = None
        time_sync_value = None
        regulator_percentage = None
        auto_time = None
        max_heat_temp = None
        screen_on_time = None
        time_sync_trigger = None

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._last_regulator_minutes: int | None = None

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if value is None:
            return
        if attrid == RUNNING_MODE_ID:
            state = (
                RunningState.Heat_State_On
                if int(value) == RUNNING_MODE_HEAT
                else RunningState.Idle
            )
            self._set_local(Thermostat.AttributeDefs.running_state.id, state)
        elif attrid == REGULATOR_ID and (minutes := _valid_minutes(value)) is not None:
            self._last_regulator_minutes = minutes

    def _regulator_on_value(self) -> int:
        return (
            _valid_minutes(self.get("regulator"))
            or self._last_regulator_minutes
            or T7E_REGULATOR_DEFAULT
        )

    def _regulator_off_value(self) -> int:
        # Husk minuttene før de nullstilles, så de kommer tilbake ved neste bytte
        if (minutes := _valid_minutes(self.get("regulator"))) is not None:
            self._last_regulator_minutes = minutes
        return REGULATOR_OFF


# --------------------------------------------------------------------------------------
# Quirks
# --------------------------------------------------------------------------------------

_TH_ID = Thermostat.cluster_id
_UI_ID = UserInterface.cluster_id
A = EdgeThermostatCluster.AttributeDefs
_STATUS_REPORTING = ReportingConfig(min_interval=0, max_interval=900, reportable_change=1)


def _builder(manufacturers: tuple[str, ...], models: tuple[str, ...]) -> QuirkBuilder:
    builder = QuirkBuilder(manufacturers[0], models[0])
    for manufacturer in manufacturers:
        for model in models:
            if (manufacturer, model) != (manufacturers[0], models[0]):
                builder = builder.applies_to(manufacturer, model)
    return builder


def _common(
    builder: QuirkBuilder, cluster: type[EdgeThermostatCluster], sensor_mode: type
) -> QuirkBuilder:
    """Felles for alle HZC-termostatene."""
    return (
        builder.replaces(cluster)
        .replaces(EdgeOnOffCluster)
        .replaces(EdgeUserInterfaceCluster)
        # Av/på dekkes av klimakortet. Level Control er oppført, men ikke i bruk (Homey).
        .prevent_default_entity_creation(endpoint_id=1, cluster_id=OnOff.cluster_id)
        .prevent_default_entity_creation(
            endpoint_id=1, cluster_id=LevelControl.cluster_id
        )
        .prevent_default_entity_creation(
            endpoint_id=1, cluster_id=_UI_ID, unique_id_suffix="keypad_lockout"
        )
        .prevent_default_entity_creation(
            endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="setpoint_change_source"
        )
        .prevent_default_entity_creation(
            endpoint_id=1,
            cluster_id=_TH_ID,
            unique_id_suffix="setpoint_change_source_timestamp",
        )
        .change_entity_metadata(
            endpoint_id=1,
            cluster_id=Metering.cluster_id,
            unique_id_suffix="summation_delivered",
            new_translation_key="namron_summation_delivered",
            new_fallback_name="Energiforbruk",
        )
        # --- Drift ---
        .enum(
            A.control_mode.name,
            EdgeControlMode,
            _TH_ID,
            translation_key="namron_control_mode",
            fallback_name="Styremodus",
        )
        # Config, ikke standard: en standard-bryter gjør at API Gateway klassifiserer
        # termostaten som bryter (switch prioriteres over climate i primary_entities).
        .switch(
            A.eco_mode.name,
            _TH_ID,
            translation_key="eco_mode",
            fallback_name="ECO",
        )
        .switch(
            A.frost_protection.name,
            _TH_ID,
            translation_key="frost_protection",
            fallback_name="Frostvakt",
        )
        # --- Status ---
        .sensor(
            Thermostat.AttributeDefs.local_temperature.name,
            _TH_ID,
            divisor=100,
            device_class=SensorDeviceClass.TEMPERATURE,
            state_class=SensorStateClass.MEASUREMENT,
            unit=UnitOfTemperature.CELSIUS,
            unique_id_suffix="local_temperature",
            translation_key="local_temperature",
            fallback_name="Temperatur",
        )
        .binary_sensor(
            A.window_open.name,
            _TH_ID,
            device_class=BinarySensorDeviceClass.WINDOW,
            reporting_config=_STATUS_REPORTING,
            translation_key="window_open",
            fallback_name="Vindu åpent",
        )
        .binary_sensor(
            A.fault.name,
            _TH_ID,
            device_class=BinarySensorDeviceClass.PROBLEM,
            attribute_converter=has_fault,
            reporting_config=ReportingConfig(
                min_interval=0, max_interval=3600, reportable_change=1
            ),
            translation_key="fault",
            fallback_name="Feil",
        )
        # --- Innstillinger ---
        .enum(
            A.sensor_mode.name,
            sensor_mode,
            _TH_ID,
            translation_key="sensor_mode",
            fallback_name="Følermodus",
        )
        .switch(
            A.window_detection.name,
            _TH_ID,
            translation_key="namron_window_detection",
            fallback_name="Åpent vindu-deteksjon",
        )
        .switch(
            UserInterface.AttributeDefs.keypad_lockout.name,
            _UI_ID,
            translation_key="child_lock",
            fallback_name="Barnesikring",
        )
    )


namron_edge_thermostat = (
    _common(
        _builder(EDGE_MANUFACTURERS, EDGE_MODELS).friendly_name(
            manufacturer="Namron", model="Edge termostat"
        ),
        EdgeThermostatCluster,
        EdgeSensorMode,
    )
    .number(
        A.regulator_percentage.name,
        _TH_ID,
        min_value=10,
        max_value=100,
        step=10,
        unit=PERCENTAGE,
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=3600, reportable_change=1
        ),
        translation_key="regulator_percentage",
        fallback_name="Effektregulator: nivå",
    )
    .number(
        A.max_heat_temp.name,
        _TH_ID,
        min_value=15,
        max_value=35,
        step=0.5,
        multiplier=0.1,
        unit=UnitOfTemperature.CELSIUS,
        translation_key="max_heat_temp",
        fallback_name="Maks varmetemperatur",
    )
    .number(
        A.backlight.name,
        _TH_ID,
        min_value=1,
        max_value=100,
        step=1,
        unit=PERCENTAGE,
        translation_key="active_backlight",
        fallback_name="Bakgrunnslys",
    )
    .enum(
        A.screen_on_time.name,
        EdgeScreenOnTime,
        _TH_ID,
        translation_key="screen_on_time",
        fallback_name="Skjerm på-tid",
    )
    # --- Tid ---
    .switch(
        A.auto_time.name,
        _TH_ID,
        translation_key="auto_time",
        fallback_name="Automatisk tid",
    )
    .write_attr_button(
        A.time_sync_trigger.name,
        1,
        _TH_ID,
        translation_key="sync_time",
        fallback_name="Synk tid",
    )
)
namron_edge_thermostat.add_to_registry()


T7 = T7EThermostatCluster.AttributeDefs

namron_t7e_thermostat = (
    _common(
        _builder(T7E_MANUFACTURERS, T7E_MODELS).friendly_name(
            manufacturer="Namron", model="Zigbee termostat 16A"
        ),
        T7EThermostatCluster,
        T7ESensorMode,
    )
    # Effektregulator-nivå: PI Heating Demand (0x0008), kun lesbar på fw 1.08. Samme
    # translation_key som de skrivbare nivåene - API Gateway gjør den skrivebeskyttet
    # fordi det er en sensor, ikke et tall.
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=_TH_ID,
        unique_id_suffix="pi_heating_demand",
        new_translation_key="regulator_percentage",
        new_fallback_name="Effektregulator: nivå",
    )
    .number(
        T7.regulator.name,
        _TH_ID,
        min_value=T7E_REGULATOR_MINUTES[0],
        max_value=T7E_REGULATOR_MINUTES[1],
        step=1,
        unit=UnitOfTime.MINUTES,
        translation_key="regulator_minutes",
        fallback_name="Effektregulator: varmeminutter",
    )
    .number(
        T7.backlight.name,
        _TH_ID,
        min_value=10,
        max_value=100,
        step=10,
        unit=PERCENTAGE,
        translation_key="idle_backlight",
        fallback_name="Bakgrunnslys i hvile",
    )
    .switch(
        T7.backlight_switch.name,
        _TH_ID,
        translation_key="backlight_switch",
        fallback_name="Bakgrunnslys",
    )
)
namron_t7e_thermostat.add_to_registry()
