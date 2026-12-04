"""Namron Simplify Termostat 16A (Zigbee), 4512795 (hvit) og 4512796 (sort).

Firmware: prosjekt T500-G, produsentkode 0x126A, endepunkt 1 (HA-tstat 0x0301).
Kilde for cluster/attributter: resources/device_clusters/T500-ZG.md

Termostaten avviker fra standard ZCL på tre punkter som ZHA sin klima-entitet ellers
ville tolket feil. Quirken oversetter dem:

1. System Mode (0x001C) er omdefinert til arbeidsmodus (Manuell/Hjem/Borte/Natt/Ferie).
   Av/på styres i stedet med On/Off-clusteret (0x0006). Quirken eksponerer derfor
   0x001C som `work_mode`, og en virtuell `system_mode` (Off/Heat) som speiler og
   styrer On/Off. ZHA sitt klimakort får dermed riktig Av/Varme.
2. HVAC Relay State (0x0029) er omdefinert: 0x00 = varmer, 0x10 = hviler. Oversettes til
   standard RunningState (Heat_State_On / Idle).
3. Settpunktgrenser: øvre grense ligger i 0x0004 (Abs Max Heat), nedre grense i 0x0005
   (Abs Min Cool). 0x0005 eksponeres som `min_heat_setpoint_limit`, så ZHA bruker den
   som laveste tillatte settpunkt. Control Sequence låses til Heating Only (enheten
   oppgir 0x04 = kjøl+varme, som ville gitt kjølemoduser i HA).

I tillegg har quirken virtuelle attributter (ID 0xFExx, sendes aldri på lufta) for ting
som ikke kan uttrykkes som én attributt = én entitet:

- Skjermelementer: hver bit i 0x8042 (aktiv) / 0x8043 (hvile) blir en egen bryter.
  Skriving gjøres som les-endre-skriv av hele bitmasken.
- PIN: «Nåværende PIN» og «Ny PIN» lagres lokalt, knappen «Sett PIN» pakker dem inn i
  0x8051 (BCD: ny PIN i øvre 16 bit, gammel i nedre). Verdiene nullstilles etter
  sending, så PIN-en ikke blir liggende i HA. «Nullstill PIN» skriver 0 til 0x8051.
- Tidssynk: lokal tid skrives til 0x800B, deretter 0x800A = true. Skjer når
  «Automatisk tid» (0x8022) er på: ved oppstart/rapport, når enheten selv setter
  0x800A, daglig kl. 03:05 (fanger sommertid/vintertid) og via knappen «Synk tid».

Utelatt med vilje:
- Ukeprogrammet (privat cluster 0xE002) – tas i API Gateway senere.
- Fabrikkreset (0x8030) – ikke definert, så den kan ikke skrives ved et uhell.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import time
from typing import Any, Final

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import ReportingConfig as ZclReportingConfig, foundation
from zigpy.zcl.clusters.general import OnOff
from zigpy.zcl.clusters.hvac import (
    ControlSequenceOfOperation,
    RunningState,
    SystemMode,
    Thermostat,
    UserInterface,
)
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import (
    PERCENTAGE,
    BinarySensorDeviceClass,
    EntityType,
    NumberDeviceClass,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfTemperature,
    UnitOfTime,
)
from zhaquirks.clusters import CustomCluster
from zha.application.platforms.number import MinHeatSetpointLimit

_LOGGER = logging.getLogger(__name__)

NAMRON_MANUFACTURER = "Namron AS"
NAMRON_MANUFACTURER_CODE: Final = 0x126A

# Attributtene 0x8000+ er IKKE produsentspesifikke på lufta, selv om noden oppgir
# produsentkode 0x126A. Verifisert på enhet (sw 0x19, 2026-12-01): lesing med
# produsentkode gir UNSUPPORTED_ATTRIBUTE, og enheten rapporterer dem uten kode.
MANUF_SPECIFIC: Final = False

# Tidssynk: sekunder siden 1970-01-01 i lokal tid (Unix-tid + UTC-offset).
# Må verifiseres mot enheten: viser den feil år, er epoken trolig 2000 (ZCL UTCTime).
TIME_SYNC_EPOCH: Final = datetime(1970, 1, 1)
TIME_SYNC_DAILY_AT: Final = (3, 5)  # 03:05 lokal tid, etter sommertid-/vintertidskifte
TIME_SYNC_MIN_INTERVAL: Final = 60  # sekunder, demper sløyfer ved rapport av 0x800A

# --- Virtuelle attributt-ID-er (lokale, sendes aldri på lufta) ---
VIRTUAL_SYSTEM_MODE_ID: Final = 0xFE1C
PIN_CURRENT_ID: Final = 0xFE50
PIN_NEW_ID: Final = 0xFE51
PIN_APPLY_ID: Final = 0xFE52
TIME_SYNC_TRIGGER_ID: Final = 0xFE53

# Styremodus (0x8041), effektnivå (0x801D) og arbeidsmodus (0x001C) endret på selve
# termostaten blir ikke rapportert (verifisert på 4512795, 2026-12-03: HA viste Termostat
# mens enheten sto i Effektregulator). Rapportering bes om via reporting_config, men
# rapporteringstabellen er full - enheten svarer INSUFFICIENT_SPACE for alle tre. Derfor
# leses de jevnlig (én forespørsel), slik at appen følger med innen dette intervallet.
REGULATION_POLL_INTERVAL: Final = 60  # sekunder
# Settpunkt for aktiv arbeidsmodus, i 0,01 °C (det ZHA sitt klimakort forventer)
VIRTUAL_HEAT_SETPOINT_ID: Final = 0xFE12

WORK_MODE_ID: Final = 0x001C
MANUAL_SETPOINT_ID: Final = 0x0012

ACTIVE_DISPLAY_ID: Final = 0x8042
IDLE_DISPLAY_ID: Final = 0x8043


# --------------------------------------------------------------------------------------
# Verdityper
# --------------------------------------------------------------------------------------


class NamronWorkMode(t.enum8):
    """Arbeidsmodus (0x001C, omdefinert System Mode)."""

    Manuell = 0x00
    Hjem = 0x01
    Borte = 0x02
    Natt = 0x03
    Ferie = 0x04


class NamronWorkDays(t.enum8):
    """Ukeprogramtype."""

    Program_5_2 = 0x00
    Program_6_1 = 0x01
    Program_7_0 = 0x02
    Program_0_7 = 0x03


class NamronSensorMode(t.enum8):
    """Hvilken føler termostaten regulerer etter."""

    Luft = 0x00
    Gulv = 0x01
    Ekstern = 0x02


class NamronSensorType(t.enum8):
    """Type tilkoblet gulv-/ekstern føler."""

    Namron = 0x00
    Annet_merke = 0x01
    Manuell_motstand = 0x02
    Ikke_tilkoblet = 0xFF


class NamronSensorBrand(t.enum8):
    """Fabrikat for tredjeparts føler."""

    CTM_47K = 0x00
    ELKO_10K = 0x01
    HEATIT_10K = 0x02
    MICROMATIC_12K = 0x03
    SG_12K = 0x04
    SCHNEIDER_10K = 0x05


class NamronSensorResistance(t.enum8):
    """Manuelt valgt følermotstand."""

    R_6_8K = 0x00
    R_10K = 0x01
    R_12K = 0x02
    R_15K = 0x03
    R_22K = 0x04
    R_33K = 0x05
    R_47K = 0x06
    R_100K = 0x07


class NamronControlMode(t.enum8):
    """Termostat eller effektregulator (fast pådrag uten føler)."""

    Termostat = 0x00
    Effektregulator = 0x01


class NamronFloorProtection(t.enum8):
    """Gulvbeskyttelse. Styrer om 0x803C er låst (Tre 27 °C, Stein 35 °C) eller fri."""

    Av = 0x00
    Tre = 0x01
    Stein = 0x02
    Egendefinert = 0x03


class NamronScheduleSnooze(t.enum8):
    """Midlertidig pause av ukeprogram."""

    Av = 0x00
    Neste_3_timer = 0x01
    Neste_6_timer = 0x02
    Neste_12_timer = 0x03
    Resten_av_dagen = 0x04
    Resten_av_uken = 0x05


class NamronTheme(t.enum8):
    """Skjermtema."""

    Mørk = 0x00
    Lys = 0x01


class NamronOnOffEnum(t.enum8):
    """Av/på kodet som ENUM8 (System_lock)."""

    Off = 0x00
    On = 0x01


class NamronScreenOnTime(t.enum8):
    """Skjerm-på-tid i sekunder (10-60). 0 = permanent på."""

    Permanent = 0x00


class NamronBlinkingBacklight(t.enum8):
    """Blink-/identifiseringssekvens for bakgrunnslys."""

    Off = 0x00
    Cycle = 0x01
    Backlight_off = 0x02
    Backlight_on = 0x03


class NamronFault(t.bitmap8):
    """Feilkoder (ERR1-ERR7 i displayet)."""

    Floor_over_limit = 0x01
    Zigbee_comm_fault = 0x02
    Ble_comm_fault = 0x04
    Internal_sensor_fault = 0x08
    Floor_sensor_fault = 0x10
    External_sensor_fault = 0x20
    Over_temperature = 0x40
    Overload = 0x80


class NamronDisplayElements(t.bitmap8):
    """Elementer som vises på skjermen (aktiv / hvile)."""

    Humidity = 0x01
    Time = 0x02
    Day = 0x04
    Date = 0x08
    Set_temperature = 0x10
    Connectivity = 0x20


# (attributtnavn-suffiks, bit, visningsnavn)
DISPLAY_ELEMENTS: Final = (
    ("humidity", NamronDisplayElements.Humidity, "luftfuktighet"),
    ("time", NamronDisplayElements.Time, "klokke"),
    ("day", NamronDisplayElements.Day, "ukedag"),
    ("date", NamronDisplayElements.Date, "dato"),
    ("set_temperature", NamronDisplayElements.Set_temperature, "innstilt temperatur"),
    ("connectivity", NamronDisplayElements.Connectivity, "tilkobling"),
)

# Virtuell bit-ID -> (kildeattributt, bitmaske). Aktiv: 0xFE40-45, hvile: 0xFE48-4D.
DISPLAY_BIT_VIRTUALS: Final[dict[int, tuple[int, int]]] = {
    **{
        0xFE40 + i: (ACTIVE_DISPLAY_ID, int(bit))
        for i, (_, bit, _) in enumerate(DISPLAY_ELEMENTS)
    },
    **{
        0xFE48 + i: (IDLE_DISPLAY_ID, int(bit))
        for i, (_, bit, _) in enumerate(DISPLAY_ELEMENTS)
    },
}

VIRTUAL_IDS: Final = frozenset(
    {
        VIRTUAL_SYSTEM_MODE_ID,
        PIN_CURRENT_ID,
        PIN_NEW_ID,
        PIN_APPLY_ID,
        TIME_SYNC_TRIGGER_ID,
        VIRTUAL_HEAT_SETPOINT_ID,
        *DISPLAY_BIT_VIRTUALS,
    }
)

# Arbeidsmodus -> (attributt som holder settpunktet, faktor til 0,01 °C).
# Verifisert på enhet: i Hjem-modus er 0x0012 = 0 og 0x8039 = 220 (22,0 °C).
SETPOINT_SOURCES: Final[dict[int, tuple[int, int]]] = {
    0x00: (MANUAL_SETPOINT_ID, 1),  # Manuell: 0x0012, 0,01 °C
    0x01: (0x8039, 10),  # Hjem, 0,1 °C
    0x02: (0x8036, 10),  # Borte, 0,1 °C
    0x03: (0x803B, 10),  # Natt, 0,1 °C
    0x04: (0x8013, 1),  # Ferie, 0,01 °C
}
SETPOINT_SOURCE_IDS: Final = frozenset(src for src, _ in SETPOINT_SOURCES.values())

# Attributter ZHA ber om rapportering på, men som er meningsløse for en ren
# varmetermostat. Enhetens rapporteringstabell er liten (INSUFFICIENT_SPACE på
# enheten 2026-12-01), så disse slås av for å frigjøre plass.
REPORTING_DISABLED: Final = frozenset(
    {
        Thermostat.AttributeDefs.occupied_cooling_setpoint.id,
        Thermostat.AttributeDefs.unoccupied_cooling_setpoint.id,
        Thermostat.AttributeDefs.unoccupied_heating_setpoint.id,
        Thermostat.AttributeDefs.occupancy.id,
        Thermostat.AttributeDefs.pi_cooling_demand.id,
        Thermostat.AttributeDefs.running_mode.id,
    }
)
REPORTING_STOP_INTERVAL: Final = 0xFFFF  # ZCL: maks-intervall 0xFFFF = slutt å rapportere

# Rå HVAC Relay State fra enheten (omdefinert) -> standard RunningState
_RELAY_STATE_HEATING: Final = 0x0000
_RELAY_STATE_IDLE: Final = 0x0010


def _mfg(attr_id: int, attr_type: Any, access: str = "rwp") -> ZCLAttributeDef:
    if not MANUF_SPECIFIC:
        return ZCLAttributeDef(
            id=attr_id, type=attr_type, access=access, is_manufacturer_specific=False
        )
    return ZCLAttributeDef(
        id=attr_id,
        type=attr_type,
        access=access,
        is_manufacturer_specific=True,
        manufacturer_code=NAMRON_MANUFACTURER_CODE,
    )


def _virtual(attr_id: int, attr_type: Any) -> ZCLAttributeDef:
    return ZCLAttributeDef(id=attr_id, type=attr_type, access="rw")


def encode_pin(new_pin: int, old_pin: int) -> int:
    """Pakk PIN-er til 0x8051: ny PIN i bit 31-16, gammel i bit 15-0, ett siffer per nibble."""
    for pin in (new_pin, old_pin):
        if not 0 <= pin <= 9999:
            raise ValueError(f"PIN må være 0-9999, fikk {pin}")
    return (int(f"{new_pin:04d}", 16) << 16) | int(f"{old_pin:04d}", 16)


def local_timestamp(now: datetime | None = None) -> int:
    """Sekunder siden TIME_SYNC_EPOCH i lokal tid (HA-containerens TZ)."""
    now = (now or datetime.now()).astimezone()
    return int((now.replace(tzinfo=None) - TIME_SYNC_EPOCH).total_seconds())


# --------------------------------------------------------------------------------------
# Clustere
# --------------------------------------------------------------------------------------


class NamronThermostatCluster(CustomCluster, Thermostat):
    """Thermostat-cluster med Namron-attributter, oversettelser og virtuelle attributter."""

    _CONSTANT_ATTRIBUTES = {
        Thermostat.AttributeDefs.ctrl_sequence_of_oper.id: (
            ControlSequenceOfOperation.Heating_Only
        ),
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        """Standard + Namron-attributter."""

        # --- Omdefinerte standardattributter ---
        # 0x001C på lufta er arbeidsmodus, ikke ZCL System Mode
        work_mode: Final = ZCLAttributeDef(
            id=WORK_MODE_ID, type=NamronWorkMode, access="rwp"
        )
        # 0x0012 er settpunktet for Manuell-modus. ZHA sitt occupied_heating_setpoint
        # er virtuell og følger aktiv arbeidsmodus (se SETPOINT_SOURCES).
        manual_setpoint: Final = ZCLAttributeDef(
            id=MANUAL_SETPOINT_ID, type=t.int16s, access="rwp"
        )
        # Brukersatt øvre grense (Temperature_upper_limit), skrivbar
        abs_max_heat_setpoint_limit: Final = ZCLAttributeDef(
            id=0x0004, type=t.int16s, access="rw"
        )
        # 0x0005 er brukersatt nedre grense (Temperature_lower_limit). Eksponeres som
        # min_heat_setpoint_limit slik at ZHA sitt klimakort bruker den som min_temp.
        min_heat_setpoint_limit: Final = ZCLAttributeDef(
            id=0x0005, type=t.int16s, access="rw"
        )
        abs_min_cool_setpoint_limit = None

        # --- Produsentspesifikke ---
        window_detection: Final = _mfg(0x8000, t.Bool)
        frost_protection: Final = _mfg(0x8001, t.Bool)
        window_open: Final = _mfg(0x8002, t.Bool, access="rp")
        work_days: Final = _mfg(0x8003, NamronWorkDays)
        sensor_mode: Final = _mfg(0x8004, NamronSensorMode)
        active_backlight: Final = _mfg(0x8005, t.uint8_t)
        fault: Final = _mfg(0x8006, NamronFault, access="rp")
        regulator_period: Final = _mfg(0x8007, t.uint8_t)
        time_sync_flag: Final = _mfg(0x800A, t.Bool)
        time_sync_value: Final = _mfg(0x800B, t.uint32_t)
        holiday_setpoint: Final = _mfg(0x8013, t.int16s)  # 0,01 °C
        regulation_mode: Final = _mfg(0x801C, t.enum8)  # ubrukt i firmware
        regulator_percentage: Final = _mfg(0x801D, t.int16s)
        auto_time: Final = _mfg(0x8022, t.Bool)
        screen_on_time: Final = _mfg(0x8029, NamronScreenOnTime)
        frost_setpoint: Final = _mfg(0x802B, t.uint8_t)  # 0,1 °C
        idle_backlight: Final = _mfg(0x8034, t.int16s)
        adaptive_heating: Final = _mfg(0x8035, t.Bool)
        away_setpoint: Final = _mfg(0x8036, t.int16s)  # 0,1 °C
        floor_sensor_type: Final = _mfg(0x8037, NamronSensorType)
        external_sensor_type: Final = _mfg(0x8038, NamronSensorType)
        home_setpoint: Final = _mfg(0x8039, t.int16s)  # 0,1 °C
        curing_time: Final = _mfg(0x803A, t.int16s)  # dager
        sleep_setpoint: Final = _mfg(0x803B, t.int16s)  # 0,1 °C
        # 0,1 °C. Er 0 når gulvbeskyttelse (0x8046) er Av - under tillatt område, så
        # API Gateway viser den som «ingen verdi». Ikke oversatt til None her: ZHA
        # oppdaterer ikke entiteten på AttributeClearedEvent, så HA ville vist gammel verdi.
        floor_temperature_limit: Final = _mfg(0x803C, t.int16s)
        idle_screen_on: Final = _mfg(0x803D, t.Bool)
        system_lock: Final = _mfg(0x803E, NamronOnOffEnum)
        schedule_enabled: Final = _mfg(0x803F, t.Bool)
        schedule_snooze: Final = _mfg(0x8040, NamronScheduleSnooze)
        control_mode: Final = _mfg(0x8041, NamronControlMode)
        active_display_elements: Final = _mfg(ACTIVE_DISPLAY_ID, NamronDisplayElements)
        idle_display_elements: Final = _mfg(IDLE_DISPLAY_ID, NamronDisplayElements)
        theme: Final = _mfg(0x8044, NamronTheme)
        # 0,01 °C - IKKE 0,1 °C som dokumentasjonen sier: enheten rapporterer 50 når
        # displayet viser 0,5 °C (verifisert på 4512795, 2026-12-01).
        hysteresis: Final = _mfg(0x8045, t.int16s)
        floor_protection_type: Final = _mfg(0x8046, NamronFloorProtection)
        blinking_backlight: Final = _mfg(0x8047, NamronBlinkingBacklight)
        pin_set: Final = _mfg(0x8051, t.uint32_t)
        mcu_version: Final = _mfg(0x8052, t.CharacterString, access="r")
        floor_sensor_brand: Final = _mfg(0x805C, NamronSensorBrand)
        external_sensor_brand: Final = _mfg(0x805D, NamronSensorBrand)
        floor_sensor_resistance: Final = _mfg(0x805E, NamronSensorResistance)
        external_sensor_resistance: Final = _mfg(0x805F, NamronSensorResistance)
        frost_active: Final = _mfg(0x8061, t.Bool, access="rp")

        # --- Virtuelle (lokale) ---
        # Off/Heat avledet fra On/Off-clusteret
        system_mode: Final = _virtual(VIRTUAL_SYSTEM_MODE_ID, SystemMode)
        occupied_heating_setpoint: Final = _virtual(VIRTUAL_HEAT_SETPOINT_ID, t.int16s)
        pin_current: Final = _virtual(PIN_CURRENT_ID, t.uint16_t)
        pin_new: Final = _virtual(PIN_NEW_ID, t.uint16_t)
        pin_apply: Final = _virtual(PIN_APPLY_ID, t.uint8_t)
        time_sync_trigger: Final = _virtual(TIME_SYNC_TRIGGER_ID, t.uint8_t)
        display_active_humidity: Final = _virtual(0xFE40, t.Bool)
        display_active_time: Final = _virtual(0xFE41, t.Bool)
        display_active_day: Final = _virtual(0xFE42, t.Bool)
        display_active_date: Final = _virtual(0xFE43, t.Bool)
        display_active_set_temperature: Final = _virtual(0xFE44, t.Bool)
        display_active_connectivity: Final = _virtual(0xFE45, t.Bool)
        display_idle_humidity: Final = _virtual(0xFE48, t.Bool)
        display_idle_time: Final = _virtual(0xFE49, t.Bool)
        display_idle_day: Final = _virtual(0xFE4A, t.Bool)
        display_idle_date: Final = _virtual(0xFE4B, t.Bool)
        display_idle_set_temperature: Final = _virtual(0xFE4C, t.Bool)
        display_idle_connectivity: Final = _virtual(0xFE4D, t.Bool)

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._last_time_sync: float | None = None
        self._time_sync_handle: asyncio.TimerHandle | None = None
        self._regulation_poll_handle: asyncio.TimerHandle | None = None
        self._pending_pin: int | None = None
        # Start pollingen med en gang (ZHA lager clusteret inne i event-loopen). Uten loop
        # (tester) gjør dette ingenting, og pollingen startes ved første oppdatering i stedet.
        self._schedule_regulation_poll()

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

    def _set_local(self, attr_id: int, value: Any) -> None:
        """Oppdater en virtuell attributt i cachen (gir AttributeUpdatedEvent)."""
        super()._update_attribute(attr_id, value)

    def update_system_mode_from_on_off(self, on: bool) -> None:
        """Kalles av On/Off-clusteret når enheten slås av/på."""
        self._set_local(VIRTUAL_SYSTEM_MODE_ID, SystemMode.Heat if on else SystemMode.Off)

    def _sync_display_bits(self, source_id: int, value: int) -> None:
        for virtual_id, (src, mask) in DISPLAY_BIT_VIRTUALS.items():
            if src == source_id:
                self._set_local(virtual_id, t.Bool(bool(int(value) & mask)))

    def _setpoint_source(self) -> tuple[int, int] | None:
        mode = self.get(WORK_MODE_ID)
        return None if mode is None else SETPOINT_SOURCES.get(int(mode))

    def _refresh_setpoint(self) -> None:
        """Oppdater virtuelt settpunkt fra kilden for aktiv arbeidsmodus."""
        source = self._setpoint_source()
        if source is None:
            return
        src, factor = source
        raw = self.get(src)
        if raw is not None:
            self._set_local(VIRTUAL_HEAT_SETPOINT_ID, t.int16s(int(raw) * factor))

    # --- Innkommende verdier ------------------------------------------------------

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        """Oversett og fordel verdier som kommer fra enheten.

        `attrid in self._quirk_attribute_updates` betyr at verdien kommer fra enheten
        (rapport eller lesing). Allerede oversatte verdier i cachen berøres ikke.
        """
        from_device = attrid in self._quirk_attribute_updates

        if (
            attrid == Thermostat.AttributeDefs.running_state.id
            and from_device
            and value is not None
        ):
            if value == _RELAY_STATE_HEATING:
                value = RunningState.Heat_State_On
            elif value == _RELAY_STATE_IDLE:
                value = RunningState.Idle

        super()._update_attribute(attrid, value)

        # Reserve hvis clusteret ble laget utenfor event-loopen: start ved første oppdatering.
        if self._regulation_poll_handle is None and self._is_active_cluster():
            self._schedule_regulation_poll()

        if value is None:
            return

        if attrid in (ACTIVE_DISPLAY_ID, IDLE_DISPLAY_ID):
            self._sync_display_bits(attrid, value)
        elif attrid == WORK_MODE_ID or attrid in SETPOINT_SOURCE_IDS:
            self._refresh_setpoint()
        elif from_device and attrid == self.AttributeDefs.auto_time.id and value:
            self._request_time_sync("automatisk tid på")
        elif from_device and attrid == self.AttributeDefs.time_sync_flag.id and value:
            self._request_time_sync("enheten satte synk-flagg")
        elif from_device and attrid == self.AttributeDefs.pin_set.id:
            self._check_pin_result(int(value))

    # --- Lesing -------------------------------------------------------------------

    async def read_attributes(
        self,
        attributes: list[int | str | ZCLAttributeDef],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> Any:
        """Virtuelle attributter besvares lokalt / fra kildeattributtene."""
        virtual = [(a, vid) for a in attributes if (vid := self._virtual_id(a))]
        if not virtual:
            return await super().read_attributes(
                attributes,
                allow_cache=allow_cache,
                only_cache=only_cache,
                manufacturer=manufacturer,
                **kwargs,
            )

        real = [a for a in attributes if self._virtual_id(a) is None]
        # Skjerm-bitene trenger kildebitmasken
        sources = {
            DISPLAY_BIT_VIRTUALS[vid][0]
            for _, vid in virtual
            if vid in DISPLAY_BIT_VIRTUALS
        }
        real_ids = {self.find_attribute(a).id for a in real}
        extra = [self.find_attribute(s).name for s in sources if s not in real_ids]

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

    async def _read_virtual(
        self, vid: int, allow_cache: bool, only_cache: bool
    ) -> Any:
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
            # Cachen oppdateres via NamronOnOffCluster._update_attribute
            return SystemMode.Heat if on_value else SystemMode.Off

        if vid == VIRTUAL_HEAT_SETPOINT_ID:
            # Arbeidsmodus først (avgjør kilden), deretter kildens settpunkt
            await super().read_attributes(
                [WORK_MODE_ID], allow_cache=allow_cache, only_cache=only_cache
            )
            source = self._setpoint_source()
            if source is None:
                return None
            await super().read_attributes(
                [source[0]], allow_cache=allow_cache, only_cache=only_cache
            )
            self._refresh_setpoint()
            return self.get(VIRTUAL_HEAT_SETPOINT_ID)

        if vid in DISPLAY_BIT_VIRTUALS:
            src, mask = DISPLAY_BIT_VIRTUALS[vid]
            src_value = self.get(src)
            if src_value is None:
                return None
            return t.Bool(bool(int(src_value) & mask))

        if vid in (PIN_CURRENT_ID, PIN_NEW_ID):
            value = self.get(vid)
            if value is None:
                value = t.uint16_t(0)
                self._set_local(vid, value)
            return value

        # Knappe-triggere har ingen tilstand
        return t.uint8_t(0)

    # --- Skriving -----------------------------------------------------------------

    async def write_attributes(
        self,
        attributes: dict[Any, Any],
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        """Virtuelle attributter oversettes før det som skal på lufta skrives."""
        records: list[foundation.WriteAttributesStatusRecord] = []
        remaining: dict[Any, Any] = {}
        display_writes: dict[int, int] = {}
        actions: list[int] = []

        for attr, value in attributes.items():
            vid = self._virtual_id(attr)
            if vid is None:
                remaining[attr] = value
            elif vid == VIRTUAL_SYSTEM_MODE_ID:
                records.append(await self._write_system_mode(SystemMode(value)))
            elif vid == VIRTUAL_HEAT_SETPOINT_ID:
                # Endring i klimakortet går til settpunktet for aktiv modus
                if self._setpoint_source() is None:
                    await super().read_attributes([WORK_MODE_ID])
                source = self._setpoint_source()
                if source is None:
                    records.append(
                        foundation.WriteAttributesStatusRecord(
                            foundation.Status.FAILURE, vid
                        )
                    )
                    continue
                src, factor = source
                remaining[self.find_attribute(src).name] = round(int(value) / factor)
            elif vid in DISPLAY_BIT_VIRTUALS:
                src, mask = DISPLAY_BIT_VIRTUALS[vid]
                current = display_writes.get(src, self.get(src))
                if current is None:
                    current = NamronDisplayElements(0x3F)  # dokumentert standard
                current = int(current)
                display_writes[src] = current | mask if value else current & ~mask
            elif vid in (PIN_CURRENT_ID, PIN_NEW_ID):
                if not 0 <= int(value) <= 9999:
                    records.append(
                        foundation.WriteAttributesStatusRecord(
                            foundation.Status.INVALID_VALUE, vid
                        )
                    )
                    continue
                self._set_local(vid, t.uint16_t(int(value)))
                records.append(
                    foundation.WriteAttributesStatusRecord(
                        foundation.Status.SUCCESS, vid
                    )
                )
            else:  # PIN_APPLY_ID / TIME_SYNC_TRIGGER_ID
                actions.append(vid)

        for src, value in display_writes.items():
            remaining[self.find_attribute(src).name] = NamronDisplayElements(value)

        if remaining:
            result = await super().write_attributes(
                remaining, manufacturer=manufacturer, **kwargs
            )
            records.extend(result[0])
            if all(r.status == foundation.Status.SUCCESS for r in result[0]):
                await self._after_real_write(remaining)

        for vid in actions:
            if vid == PIN_APPLY_ID:
                records.append(await self._apply_pin())
            else:
                records.append(await self.sync_time())

        # zigpy-konvensjon: én SUCCESS-post betyr at alt gikk bra
        failed = [r for r in records if r.status != foundation.Status.SUCCESS]
        if not failed:
            return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
        return [failed]

    async def _after_real_write(self, written: dict[Any, Any]) -> None:
        for attr, value in written.items():
            attr_id = self.find_attribute(attr).id
            if attr_id in (ACTIVE_DISPLAY_ID, IDLE_DISPLAY_ID):
                # zigpy oppdaterer cachen direkte ved skriving, ikke via
                # _update_attribute, så bit-bryterne må oppdateres her
                self._sync_display_bits(attr_id, value)
            elif attr_id == WORK_MODE_ID or attr_id in SETPOINT_SOURCE_IDS:
                # Ny modus kan bety ny kilde: les den hvis vi ikke har verdien
                source = self._setpoint_source()
                if source is not None and self.get(source[0]) is None:
                    await super().read_attributes([source[0]])
                self._refresh_setpoint()
            elif attr_id == self.AttributeDefs.auto_time.id and value:
                await self.sync_time()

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

        status = getattr(rsp, "status", None)
        if status is None and isinstance(rsp, (list, tuple)) and len(rsp) > 1:
            status = rsp[1]
        if status != foundation.Status.SUCCESS:
            return foundation.WriteAttributesStatusRecord(
                foundation.Status.FAILURE, VIRTUAL_SYSTEM_MODE_ID
            )

        on_off._update_attribute(
            OnOff.AttributeDefs.on_off.id, mode == SystemMode.Heat
        )
        return foundation.WriteAttributesStatusRecord(
            foundation.Status.SUCCESS, VIRTUAL_SYSTEM_MODE_ID
        )

    # --- PIN ----------------------------------------------------------------------

    async def _apply_pin(self) -> foundation.WriteAttributesStatusRecord:
        old_pin = int(self.get(PIN_CURRENT_ID) or 0)
        new_pin = int(self.get(PIN_NEW_ID) or 0)
        value = encode_pin(new_pin, old_pin)

        result = await super().write_attributes({self.AttributeDefs.pin_set.name: value})
        status = result[0][0].status

        # Ikke la PIN-ene bli liggende i HA, uansett utfall
        self._set_local(PIN_CURRENT_ID, t.uint16_t(0))
        self._set_local(PIN_NEW_ID, t.uint16_t(0))

        if status == foundation.Status.SUCCESS:
            self._pending_pin = value >> 16
        return foundation.WriteAttributesStatusRecord(status, PIN_APPLY_ID)

    def _check_pin_result(self, value: int) -> None:
        """MCU svarer med gjeldende PIN i nedre 16 bit: lik ny PIN = endret."""
        if self._pending_pin is None:
            return
        expected, self._pending_pin = self._pending_pin, None
        if (value & 0xFFFF) == expected:
            _LOGGER.info("[%s] PIN endret", self.endpoint.device.ieee)
        else:
            _LOGGER.warning(
                "[%s] PIN ikke endret: nåværende PIN var feil",
                self.endpoint.device.ieee,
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
        """Skriv lokal tid til 0x800B, deretter 0x800A = true (i to steg, i rekkefølge)."""
        self._last_time_sync = time.monotonic()
        A = self.AttributeDefs
        status = foundation.Status.FAILURE
        try:
            result = await super().write_attributes(
                {A.time_sync_value.name: local_timestamp()}
            )
            status = result[0][0].status
            if status == foundation.Status.SUCCESS:
                result = await super().write_attributes({A.time_sync_flag.name: True})
                status = result[0][0].status
        finally:
            self._schedule_daily_time_sync()
        return foundation.WriteAttributesStatusRecord(status, TIME_SYNC_TRIGGER_ID)

    def _schedule_daily_time_sync(self) -> None:
        if self._time_sync_handle is not None:
            self._time_sync_handle.cancel()
        now = datetime.now().astimezone()
        hour, minute = TIME_SYNC_DAILY_AT
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        self._time_sync_handle = asyncio.get_running_loop().call_later(
            (target - now).total_seconds(), self._daily_time_sync
        )

    def _daily_time_sync(self) -> None:
        self._time_sync_handle = None
        if self.get(self.AttributeDefs.auto_time.id):
            self.create_catching_task(self.sync_time())

    # --- Jevnlig lesing av styremodus/effektnivå --------------------------------------

    def _schedule_regulation_poll(self) -> None:
        if self._regulation_poll_handle is not None:
            self._regulation_poll_handle.cancel()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # ingen loop (f.eks. ved import i tester) - startes senere
            return
        self._regulation_poll_handle = loop.call_later(
            REGULATION_POLL_INTERVAL, self._regulation_poll_tick
        )

    def _is_active_cluster(self) -> bool:
        """Er dette clusteret det enheten faktisk bruker nå?

        Etter reconfigure/ny paring lager ZHA nye device-/cluster-objekter. Gamle instanser
        skal da slutte å polle, ellers leses enheten flere ganger per intervall.
        """
        try:
            device = self.endpoint.device
            return (
                device.application.devices.get(device.ieee) is device
                and self.endpoint.in_clusters.get(self.cluster_id) is self
            )
        except AttributeError:
            return False

    def _regulation_poll_tick(self) -> None:
        self._regulation_poll_handle = None
        if not self._is_active_cluster():
            return  # enheten er fjernet eller erstattet - ikke start igjen
        self.create_catching_task(self.poll_regulation())

    async def poll_regulation(self) -> None:
        """Les styremodus, effektnivå og arbeidsmodus (én forespørsel), og planlegg neste."""
        A = self.AttributeDefs
        try:
            await self.read_attributes(
                [A.control_mode.name, A.regulator_percentage.name, A.work_mode.name],
                allow_cache=False,
            )
        except Exception:  # noqa: BLE001 - enheten kan være utilgjengelig en stund
            _LOGGER.debug(
                "[%s] Kunne ikke lese styremodus", self.endpoint.device.ieee, exc_info=True
            )
        finally:
            self._schedule_regulation_poll()

    # --- Rapportering / konfigurasjon --------------------------------------------

    async def configure_reporting_multiple(
        self, config: dict[ZCLAttributeDef, Any], *args, **kwargs
    ) -> dict[ZCLAttributeDef, foundation.Status]:
        """Tilpass rapportering til enhetens lille rapporteringstabell.

        - Virtuelle attributter rapporteres ikke fra enheten. For settpunktet settes
          rapportering i stedet på kilden for aktiv arbeidsmodus.
        - Meningsløse attributter (REPORTING_DISABLED) slås av først, slik at
          plassene i tabellen frigjøres før resten konfigureres.
        """
        handled: list[ZCLAttributeDef] = []
        disable: dict[ZCLAttributeDef, Any] = {}
        remaining: dict[ZCLAttributeDef, Any] = {}

        for attr_def, cfg in config.items():
            vid = self._virtual_id(attr_def)
            if vid is not None:
                handled.append(attr_def)
                source = self._setpoint_source()
                if vid == VIRTUAL_HEAT_SETPOINT_ID and source is not None:
                    remaining[self.find_attribute(source[0])] = cfg
            elif attr_def.id in REPORTING_DISABLED:
                handled.append(attr_def)
                disable[attr_def] = ZclReportingConfig(
                    min_interval=0,
                    max_interval=REPORTING_STOP_INTERVAL,
                    reportable_change=0,
                )
            else:
                remaining[attr_def] = cfg

        result: dict[ZCLAttributeDef, foundation.Status] = {}
        if disable:
            try:
                await super().configure_reporting_multiple(disable, *args, **kwargs)
            except Exception:  # noqa: BLE001 - frigjøring er best effort
                _LOGGER.debug("Kunne ikke slå av rapportering", exc_info=True)
        if remaining:
            result.update(
                await super().configure_reporting_multiple(remaining, *args, **kwargs)
            )
        # ZHA forventer bare nøklene den ba om (kildeattributtet er en intern detalj)
        out = {a: s for a, s in result.items() if a in config}
        for attr_def in handled:
            out.setdefault(attr_def, foundation.Status.SUCCESS)
        return out

    async def _read_all_namron_attributes(self) -> None:
        """Les alle reelle Namron-/omdefinerte attributter fra enheten.

        ZHA initialiserer bare fra cache ved oppstart. Uten denne lesingen står
        quirk-entitetene som «ukjent» til enheten tilfeldigvis rapporterer.
        Kjøres ved (re)konfigurering.
        """
        names = [
            attr_def.name
            for attr_def in self.attributes.values()
            if attr_def.id not in VIRTUAL_IDS
            and (
                attr_def.id >= 0x8000
                or attr_def.id
                in (0x0004, 0x0005, 0x0010, MANUAL_SETPOINT_ID, WORK_MODE_ID)
            )
            and foundation.ZCLAttributeAccess.Read in attr_def.access
        ]
        try:
            await self.read_attributes(names)
        except Exception:  # noqa: BLE001 - konfigurering skal ikke stoppe på dette
            _LOGGER.warning(
                "[%s] Kunne ikke lese Namron-attributter", self.endpoint.device.ieee,
                exc_info=True,
            )
        self._refresh_setpoint()

    async def apply_custom_configuration(self, *args, **kwargs) -> None:
        """Bind On/Off og sett opp rapportering, siden av/på-tilstanden bor der.

        ZHA sin standard bryter-entitet for On/Off er fjernet (klimakortet dekker
        av/på), og da ville ZHA ellers ikke bundet clusteret.
        """
        await self._read_all_namron_attributes()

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


class NamronOnOffCluster(CustomCluster, OnOff):
    """On/Off (Shut_down): speiler tilstanden til termostatens virtuelle system_mode."""

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if attrid != OnOff.AttributeDefs.on_off.id or value is None:
            return
        thermostat = self.endpoint.in_clusters.get(Thermostat.cluster_id)
        if isinstance(thermostat, NamronThermostatCluster):
            thermostat.update_system_mode_from_on_off(bool(value))


class NamronUserInterfaceCluster(CustomCluster, UserInterface):
    """Keypad Lockout brukes som barnesikring: 0x00 = av, 0x01 = på."""


# --------------------------------------------------------------------------------------
# Quirk
# --------------------------------------------------------------------------------------

_TH_ID = NamronThermostatCluster.cluster_id
A = NamronThermostatCluster.AttributeDefs

# Gyldig område for nedre temperaturgrense (0x0005), fra enhetens meny.
MIN_SETPOINT_LIMIT_RANGE: Final = (5, 40)


class NamronMinHeatSetpointLimit(MinHeatSetpointLimit):
    """ZHA sin nedre settpunktgrense med Namron sitt faste område (5-40 °C).

    ZHA henter grensene fra 0x0003 (Abs Min Heat) og 0x0006 (Max Heat), som termostaten
    ikke har - da blir området -273,15 til 327,67 °C. Erstattes i stedet for å fjernes,
    så unique_id (og dermed HA-entiteten og appens setting-id) beholdes.
    """

    def recompute_capabilities(self) -> None:
        super().recompute_capabilities()
        self._attr_native_min_value, self._attr_native_max_value = MIN_SETPOINT_LIMIT_RANGE


def _temp_number(
    builder: QuirkBuilder,
    attribute: ZCLAttributeDef,
    *,
    min_value: float,
    max_value: float,
    step: float,
    multiplier: float,
    translation_key: str,
    fallback_name: str,
) -> QuirkBuilder:
    return builder.number(
        attribute.name,
        _TH_ID,
        min_value=min_value,
        max_value=max_value,
        step=step,
        unit=UnitOfTemperature.CELSIUS,
        multiplier=multiplier,
        device_class=NumberDeviceClass.TEMPERATURE,
        entity_type=EntityType.CONFIG,
        translation_key=translation_key,
        fallback_name=fallback_name,
    )


namron_thermostat = (
    QuirkBuilder(NAMRON_MANUFACTURER, "4512795")  # hvit
    .applies_to(NAMRON_MANUFACTURER, "4512796")  # sort
    .friendly_name(manufacturer="Namron", model="Simplify Termostat 16A")
    .replaces(NamronThermostatCluster)
    .replaces(NamronOnOffCluster)
    .replaces(NamronUserInterfaceCluster)
    # Av/på dekkes av klimakortet (virtuell system_mode) - ingen egen bryter
    .prevent_default_entity_creation(endpoint_id=1, cluster_id=OnOff.cluster_id)
    # Enheten har ikke 0x0030/0x0032 (kilde for settpunktendring) - alltid «ukjent»
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="setpoint_change_source"
    )
    .prevent_default_entity_creation(
        endpoint_id=1,
        cluster_id=_TH_ID,
        unique_id_suffix="setpoint_change_source_timestamp",
    )
    .replaces_entity(
        MinHeatSetpointLimit,
        NamronMinHeatSetpointLimit,
        endpoint_id=1,
        cluster_id=_TH_ID,
    )
    # Norske navn på ZHA sine egne entiteter. Egen translation_key gjør at HA bruker
    # fallback_name i stedet for sin (engelske) tekst.
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=_TH_ID,
        unique_id_suffix="min_heat_setpoint_limit",
        new_translation_key="namron_min_heat_setpoint_limit",
        new_fallback_name="Nedre temperaturgrense",
    )
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=_TH_ID,
        unique_id_suffix="pi_heating_demand",
        new_translation_key="namron_pi_heating_demand",
        new_fallback_name="Varmebehov",
        new_entity_category=EntityType.DIAGNOSTIC,
    )
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=0x0702,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
    )
    # --- Drift ---
    .enum(
        A.work_mode.name,
        NamronWorkMode,
        _TH_ID,
        entity_type=EntityType.STANDARD,
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=900, reportable_change=1
        ),
        translation_key="work_mode",
        fallback_name="Arbeidsmodus",
    )
    .enum(
        A.schedule_snooze.name,
        NamronScheduleSnooze,
        _TH_ID,
        entity_type=EntityType.STANDARD,
        translation_key="schedule_snooze",
        fallback_name="Pause ukeprogram",
    )
    .switch(
        A.schedule_enabled.name,
        _TH_ID,
        translation_key="schedule_enabled",
        fallback_name="Ukeprogram",
    )
    .binary_sensor(
        A.window_open.name,
        _TH_ID,
        device_class=BinarySensorDeviceClass.WINDOW,
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=900, reportable_change=1
        ),
        translation_key="window_open",
        fallback_name="Vindu åpent",
    )
    .binary_sensor(
        A.frost_active.name,
        _TH_ID,
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_type=EntityType.DIAGNOSTIC,
        translation_key="frost_protection_active",
        fallback_name="Frostvakt aktiv",
    )
    .binary_sensor(
        A.fault.name,
        _TH_ID,
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_type=EntityType.DIAGNOSTIC,
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=3600, reportable_change=1
        ),
        translation_key="fault",
        fallback_name="Feil",
    )
    # Målt temperatur som egen sensor. Klimakortet har den bare som attributt, og HA lager
    # ikke langtidsstatistikk av attributter - uten denne har Innsikt-fanen bare noen dagers
    # temperaturhistorikk (recorderens purge_keep_days). Rapporteringen settes allerede opp
    # av ZHA sin termostat-handler.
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
    .sensor(
        A.mcu_version.name,
        _TH_ID,
        entity_type=EntityType.DIAGNOSTIC,
        initially_disabled=True,
        translation_key="mcu_version",
        fallback_name="MCU-versjon",
    )
)

# --- Settpunkter, grenser og regulering ---
# Nedre grense (0x0005) og temperaturforskyvning (0x0010) lager ZHA selv.
for _attr, _min, _max, _step, _mult, _key, _name in (
    (A.home_setpoint, 5, 40, 0.5, 0.1, "home_setpoint", "Hjemmetemperatur"),
    (A.away_setpoint, 5, 40, 0.5, 0.1, "away_setpoint", "Bortetemperatur"),
    (A.sleep_setpoint, 5, 40, 0.5, 0.1, "sleep_setpoint", "Natttemperatur"),
    # Unntaket: Holiday er 0,01 °C på Zigbee-siden
    (A.holiday_setpoint, 5, 40, 0.5, 0.01, "holiday_setpoint", "Ferietemperatur"),
    (A.frost_setpoint, 5, 10, 1, 0.1, "frost_setpoint", "Frostvakt-temperatur"),
    (
        A.abs_max_heat_setpoint_limit,
        5, 40, 0.5, 0.01,
        "namron_max_heat_setpoint_limit", "Øvre temperaturgrense",
    ),
    (A.hysteresis, 0.5, 5, 0.5, 0.01, "hysteresis", "Hysterese"),
    (
        A.floor_temperature_limit,
        25, 40, 0.5, 0.1,
        "floor_temperature_limit", "Maks gulvtemperatur",
    ),
):
    _temp_number(
        namron_thermostat,
        _attr,
        min_value=_min,
        max_value=_max,
        step=_step,
        multiplier=_mult,
        translation_key=_key,
        fallback_name=_name,
    )

# --- Skjermelementer: én bryter per bit, aktiv og hvile ---
# Hvileskjermen endres sjelden og er slått av som standard.
for _state, _state_name, _disabled in (
    ("active", "Skjerm aktiv", False),
    ("idle", "Skjerm hvile", True),
):
    for _suffix, _bit, _label in DISPLAY_ELEMENTS:
        namron_thermostat.switch(
            f"display_{_state}_{_suffix}",
            _TH_ID,
            initially_disabled=_disabled,
            translation_key=f"display_{_state}_{_suffix}",
            fallback_name=f"{_state_name}: {_label}",
        )

(
    namron_thermostat.switch(
        A.window_detection.name,
        _TH_ID,
        translation_key="namron_window_detection",
        fallback_name="Åpent vindu-deteksjon",
    )
    .switch(
        A.frost_protection.name,
        _TH_ID,
        translation_key="frost_protection",
        fallback_name="Frostvakt",
    )
    .switch(
        A.adaptive_heating.name,
        _TH_ID,
        translation_key="adaptive_heating",
        fallback_name="Adaptiv oppvarming",
    )
    .switch(
        A.system_lock.name,
        _TH_ID,
        translation_key="system_lock",
        fallback_name="Systemlås",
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
    # --- PIN ---
    .number(
        A.pin_current.name,
        _TH_ID,
        min_value=0,
        max_value=9999,
        step=1,
        mode="box",
        initially_disabled=True,
        translation_key="pin_current",
        fallback_name="Nåværende PIN",
    )
    .number(
        A.pin_new.name,
        _TH_ID,
        min_value=0,
        max_value=9999,
        step=1,
        mode="box",
        initially_disabled=True,
        translation_key="pin_new",
        fallback_name="Ny PIN",
    )
    .write_attr_button(
        A.pin_apply.name,
        1,
        _TH_ID,
        initially_disabled=True,
        translation_key="pin_apply",
        fallback_name="Sett PIN",
    )
    .write_attr_button(
        A.pin_set.name,
        0,
        _TH_ID,
        initially_disabled=True,
        translation_key="pin_reset",
        fallback_name="Nullstill PIN",
    )
    # --- Regulering ---
    .enum(
        A.control_mode.name,
        NamronControlMode,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        # Be enheten melde fra ved bytte - se REGULATION_POLL_INTERVAL for reserveløsningen.
        reporting_config=ReportingConfig(
            min_interval=0, max_interval=3600, reportable_change=1
        ),
        translation_key="namron_control_mode",
        fallback_name="Styremodus",
    )
    .number(
        A.regulator_period.name,
        _TH_ID,
        min_value=1,
        max_value=30,
        step=1,
        unit=UnitOfTime.MINUTES,
        initially_disabled=True,
        translation_key="regulator_period",
        fallback_name="Effektregulator: periode",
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
        # Aktiv som standard: appen viser dette som %-velger i effektregulator-modus.
        translation_key="regulator_percentage",
        fallback_name="Effektregulator: nivå",
    )
    .enum(
        A.work_days.name,
        NamronWorkDays,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        translation_key="work_days",
        fallback_name="Ukeprogramtype",
    )
    # --- Følere ---
    .enum(
        A.sensor_mode.name,
        NamronSensorMode,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        translation_key="sensor_mode",
        fallback_name="Følermodus",
    )
    .enum(
        A.floor_sensor_type.name,
        NamronSensorType,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        translation_key="floor_sensor_type",
        fallback_name="Gulvføler: type",
    )
    .enum(
        A.floor_sensor_brand.name,
        NamronSensorBrand,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="floor_sensor_brand",
        fallback_name="Gulvføler: merke",
    )
    .enum(
        A.floor_sensor_resistance.name,
        NamronSensorResistance,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="floor_sensor_resistance",
        fallback_name="Gulvføler: motstand",
    )
    .enum(
        A.external_sensor_type.name,
        NamronSensorType,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="external_sensor_type",
        fallback_name="Ekstern føler: type",
    )
    .enum(
        A.external_sensor_brand.name,
        NamronSensorBrand,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="external_sensor_brand",
        fallback_name="Ekstern føler: merke",
    )
    .enum(
        A.external_sensor_resistance.name,
        NamronSensorResistance,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        initially_disabled=True,
        translation_key="external_sensor_resistance",
        fallback_name="Ekstern føler: motstand",
    )
    .enum(
        A.floor_protection_type.name,
        NamronFloorProtection,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        translation_key="floor_protection_type",
        fallback_name="Gulvbeskyttelse",
    )
    .number(
        A.curing_time.name,
        _TH_ID,
        min_value=0,
        max_value=40,
        step=1,
        unit=UnitOfTime.DAYS,
        translation_key="curing_time",
        fallback_name="Uttørking av gulv",
    )
    # --- Skjerm ---
    .number(
        A.active_backlight.name,
        _TH_ID,
        min_value=10,
        max_value=100,
        step=10,
        unit=PERCENTAGE,
        translation_key="active_backlight",
        fallback_name="Bakgrunnslys aktiv",
    )
    .number(
        A.idle_backlight.name,
        _TH_ID,
        min_value=10,
        max_value=100,
        step=10,
        unit=PERCENTAGE,
        translation_key="idle_backlight",
        fallback_name="Bakgrunnslys hvile",
    )
    .number(
        A.screen_on_time.name,
        _TH_ID,
        min_value=0,
        max_value=60,
        step=1,
        unit=UnitOfTime.SECONDS,
        translation_key="screen_on_time",
        fallback_name="Skjerm på-tid (0 = alltid)",
    )
    .switch(
        A.idle_screen_on.name,
        _TH_ID,
        translation_key="idle_screen_on",
        fallback_name="Skjerm på i hvile",
    )
    .enum(
        A.theme.name,
        NamronTheme,
        _TH_ID,
        entity_type=EntityType.CONFIG,
        translation_key="theme",
        fallback_name="Tema",
    )
    .add_to_registry()
)
