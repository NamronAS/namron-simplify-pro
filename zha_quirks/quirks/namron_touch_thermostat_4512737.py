"""Namron Zigbee Touch termostat, 4512737 (hvit) og 4512738 (sort).

Sunricher-firmware (samme familie som panelovnene 540139x), endepunkt 1 med Thermostat,
Metering og Electrical Measurement. Kilde: Homey-driveren `drivers/4512737` (Namron sin
offisielle driver). Z2M (`namron.ts`, 4512737/4512738) har flere innstillinger, men de er
ikke tatt med - Homey gjelder. Ingen testenhet (2026-12-04).

Quirken oversetter det ZHA ellers ville vist feil:

1. Borte-modus: Sunricher-attributt 0x2002 = 1 betyr borte. Da gjelder settpunktet i
   Unoccupied Heating Setpoint (0x0014), ellers Occupied (0x0012). ZHA sitt
   `occupied_heating_setpoint` er virtuelt og følger aktivt settpunkt, både ved lesing og
   skriving - som Homey. Borte vises som egen status (kan ikke settes fra Homey heller).
2. Målt temperatur følger styringstypen (0x1003), som i Homey: Rom = romføler (0x0000),
   Gulv = gulvføler (Outdoor Temperature, 0x0001), Rom+gulv = den laveste. ZHA sin
   `local_temperature` er virtuell. Rom- og gulvtemperatur finnes også som egne sensorer.
   Gulvføler under -100 °C (0x8000 = ikke tilkoblet) regnes som ingen verdi.
3. Energi: Homey bruker fast faktor 0,1 kWh og ignorerer enhetens divisor. Quirken setter
   divisor 10 og multiplikator 1 som konstanter.

Modus: ZHA viser Av/Varme (Control Sequence låst til Heating Only). Enheten har også Auto og
Tørk (System Mode 1/8) - settes de på termostaten, vises de i HA, men kan ikke velges fra
appen. Ukeprogrammet hører til API Gateway.

TODO (verifiser på enhet):
- Produsentkode 0x1224 på 0x1003, 0x100A og 0x2002 (som Homey).
- At 0x2002 (borte) og 0x1003 (styringstype) rapporteres når de endres på termostaten.
- Energiskalaen (Homey: fast 0,1).
"""

from __future__ import annotations

import logging
from typing import Any, Final

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import foundation
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, Thermostat
from zigpy.zcl.clusters.smartenergy import Metering
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import (
    EntityPlatform,
    EntityType,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfTemperature,
)
from zhaquirks.clusters import CustomCluster

_LOGGER = logging.getLogger(__name__)

NAMRON_MANUFACTURERS: Final = (
    "NAMRON AS",
    "Namron AS",
    "NAMRON  AS",
    "NAMRON As",
    "Namron As",
    "namron as",
)
TOUCH_MODELS: Final = ("4512737", "4512738")

SUNRICHER_MANUFACTURER_CODE: Final = 0x1224

ROOM_TEMPERATURE_ID: Final = 0x0000
FLOOR_TEMPERATURE_ID: Final = 0x0001  # Outdoor Temperature brukes til gulvføler
OCCUPIED_SETPOINT_ID: Final = 0x0012
UNOCCUPIED_SETPOINT_ID: Final = 0x0014
CONTROL_TYPE_ID: Final = 0x1003
AWAY_ID: Final = 0x2002
AWAY_ON: Final = 0x01

VIRTUAL_TEMPERATURE_ID: Final = 0xFE00
VIRTUAL_SETPOINT_ID: Final = 0xFE12
VIRTUAL_IDS: Final = frozenset({VIRTUAL_TEMPERATURE_ID, VIRTUAL_SETPOINT_ID})

# Gulvføler under dette (0,01 °C) = ikke tilkoblet (Homey: temp < -100 °C)
MIN_VALID_TEMPERATURE: Final = -10000

ENERGY_DIVISOR: Final = 10
ENERGY_MULTIPLIER: Final = 1


class TouchControlType(t.enum8):
    """Styringstype (0x1003): hvilken føler termostaten regulerer etter."""

    Rom = 0x00
    Gulv = 0x01
    Rom_og_gulv = 0x02
    Annet = 0x03


def _sunricher(attr_id: int, attr_type: Any, access: str = "rwp") -> ZCLAttributeDef:
    return ZCLAttributeDef(
        id=attr_id,
        type=attr_type,
        access=access,
        manufacturer_code=SUNRICHER_MANUFACTURER_CODE,
    )


def _virtual(attr_id: int, attr_type: Any) -> ZCLAttributeDef:
    return ZCLAttributeDef(id=attr_id, type=attr_type, access="rw")


def valid_temperature(value: Any) -> int | None:
    """Rå temperatur (0,01 °C), eller None hvis føleren ikke er tilkoblet."""
    if value is None or int(value) < MIN_VALID_TEMPERATURE:
        return None
    return int(value)


def temperature_celsius(value: Any) -> float | None:
    """°C for en temperatur-sensor. ZHA bruker konverteren i stedet for divisor."""
    raw = valid_temperature(value)
    return None if raw is None else round(raw / 100, 2)


def is_away(value: Any) -> bool | None:
    return None if value is None else int(value) == AWAY_ON


def measured_temperature(control_type: Any, room: Any, floor: Any) -> int | None:
    """Temperaturen termostaten regulerer etter (som Homey sin measure_temperature)."""
    room, floor = valid_temperature(room), valid_temperature(floor)
    mode = None if control_type is None else int(control_type)
    if mode == TouchControlType.Gulv:
        return floor
    if mode == TouchControlType.Rom_og_gulv:
        values = [v for v in (room, floor) if v is not None]
        return min(values) if values else None
    return room


class TouchThermostatCluster(CustomCluster, Thermostat):
    """Termostat med borte-avhengig settpunkt og styringstype-avhengig målt temperatur."""

    _CONSTANT_ATTRIBUTES = {
        Thermostat.AttributeDefs.ctrl_sequence_of_oper.id: (
            ControlSequenceOfOperation.Heating_Only
        ),
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        # Reelle attributter under egne navn - ZHA sine navn er virtuelle (under)
        room_temperature: Final = ZCLAttributeDef(
            id=ROOM_TEMPERATURE_ID, type=t.int16s, access="rp"
        )
        floor_temperature: Final = ZCLAttributeDef(
            id=FLOOR_TEMPERATURE_ID, type=t.int16s, access="rp"
        )
        home_setpoint: Final = ZCLAttributeDef(
            id=OCCUPIED_SETPOINT_ID, type=t.int16s, access="rwp"
        )
        control_type: Final = _sunricher(CONTROL_TYPE_ID, TouchControlType)
        hysteresis: Final = _sunricher(0x100A, t.uint8_t)  # 0,1 °C
        away: Final = _sunricher(AWAY_ID, t.enum8, access="rp")

        local_temperature: Final = _virtual(VIRTUAL_TEMPERATURE_ID, t.int16s)
        occupied_heating_setpoint: Final = _virtual(VIRTUAL_SETPOINT_ID, t.int16s)
        outdoor_temperature = None

    # Virtuell -> reelle kilder (lesing og rapportering)
    _SOURCES: Final = {
        VIRTUAL_TEMPERATURE_ID: (ROOM_TEMPERATURE_ID, FLOOR_TEMPERATURE_ID, CONTROL_TYPE_ID),
        VIRTUAL_SETPOINT_ID: (OCCUPIED_SETPOINT_ID, UNOCCUPIED_SETPOINT_ID, AWAY_ID),
    }

    # --- Hjelpere -----------------------------------------------------------------

    def _virtual_id(self, attr: Any) -> int | None:
        try:
            attr_id = self.find_attribute(attr).id
        except KeyError:
            return None
        return attr_id if attr_id in VIRTUAL_IDS else None

    def _set_local(self, attr_id: int, value: Any) -> None:
        super()._update_attribute(attr_id, value)

    def _away(self) -> bool:
        return bool(is_away(self.get("away")))

    def _active_setpoint_id(self) -> int:
        return UNOCCUPIED_SETPOINT_ID if self._away() else OCCUPIED_SETPOINT_ID

    def _refresh(self) -> None:
        temperature = measured_temperature(
            self.get("control_type"),
            self.get(ROOM_TEMPERATURE_ID),
            self.get(FLOOR_TEMPERATURE_ID),
        )
        if temperature is not None:
            self._set_local(VIRTUAL_TEMPERATURE_ID, t.int16s(temperature))
        setpoint = self.get(self._active_setpoint_id())
        if setpoint is not None:
            self._set_local(VIRTUAL_SETPOINT_ID, t.int16s(int(setpoint)))

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if any(attrid in sources for sources in self._SOURCES.values()):
            self._refresh()

    # --- Lesing -------------------------------------------------------------------

    async def read_attributes(
        self,
        attributes: list[int | str | ZCLAttributeDef],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> Any:
        virtual = [(a, vid) for a in attributes if (vid := self._virtual_id(a))]
        real = [a for a in attributes if self._virtual_id(a) is None]
        if not virtual:
            return await super().read_attributes(
                attributes,
                allow_cache=allow_cache,
                only_cache=only_cache,
                manufacturer=manufacturer,
                **kwargs,
            )

        real_ids = {self.find_attribute(a).id for a in real}
        extra_ids = {
            src for _, vid in virtual for src in self._SOURCES[vid] if src not in real_ids
        }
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
        # Kildene leses hver for seg: de private (0x1003/0x2002) har egen produsentkode
        for src in sorted(extra_ids):
            try:
                await super().read_attributes(
                    [src], allow_cache=allow_cache, only_cache=only_cache
                )
            except Exception:  # noqa: BLE001 - en manglende kilde skal ikke stoppe resten
                _LOGGER.debug("Kunne ikke lese 0x%04X", src, exc_info=True)
        self._refresh()

        for attr, vid in virtual:
            value = self.get(vid)
            if value is None:
                failure[attr] = foundation.Status.FAILURE
            else:
                success[attr] = value
        return success, failure

    # --- Skriving -----------------------------------------------------------------

    async def write_attributes(
        self,
        attributes: dict[Any, Any],
        manufacturer: int | Any = UNDEFINED,
        **kwargs,
    ) -> list[list[foundation.WriteAttributesStatusRecord]]:
        remaining: dict[Any, Any] = {}
        records: list[foundation.WriteAttributesStatusRecord] = []
        for attr, value in attributes.items():
            vid = self._virtual_id(attr)
            if vid == VIRTUAL_SETPOINT_ID:
                # Settpunktet for aktiv modus (borte eller hjemme), som Homey
                remaining[self.find_attribute(self._active_setpoint_id()).name] = value
            elif vid is not None:
                records.append(
                    foundation.WriteAttributesStatusRecord(
                        foundation.Status.READ_ONLY, vid
                    )
                )
            else:
                remaining[attr] = value

        if remaining:
            result = await super().write_attributes(
                remaining, manufacturer=manufacturer, **kwargs
            )
            records.extend(result[0])
            # zigpy oppdaterer cachen direkte ved skriving, ikke via _update_attribute
            self._refresh()

        failed = [r for r in records if r.status != foundation.Status.SUCCESS]
        if not failed:
            return [[foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]
        return [failed]

    # --- Rapportering -------------------------------------------------------------

    async def configure_reporting_multiple(
        self, config: dict[ZCLAttributeDef, Any], *args, **kwargs
    ) -> dict[ZCLAttributeDef, foundation.Status]:
        """Virtuelle attributter rapporteres via kildene (standard-kildene her; de private
        settes opp av entitetene sine med riktig produsentkode)."""
        handled: list[ZCLAttributeDef] = []
        remaining: dict[ZCLAttributeDef, Any] = {}
        for attr_def, cfg in config.items():
            vid = self._virtual_id(attr_def)
            if vid is None:
                remaining[attr_def] = cfg
                continue
            handled.append(attr_def)
            for src in self._SOURCES[vid]:
                if src in (ROOM_TEMPERATURE_ID, FLOOR_TEMPERATURE_ID, OCCUPIED_SETPOINT_ID,
                           UNOCCUPIED_SETPOINT_ID):
                    remaining.setdefault(self.find_attribute(src), cfg)

        result: dict[ZCLAttributeDef, foundation.Status] = {}
        if remaining:
            result.update(
                await super().configure_reporting_multiple(remaining, *args, **kwargs)
            )
        out = {a: s for a, s in result.items() if a in config}
        for attr_def in handled:
            out.setdefault(attr_def, foundation.Status.SUCCESS)
        return out


class TouchMetering(CustomCluster, Metering):
    """Energi i 0,1 kWh - fast skala som Homey (enhetens divisor brukes ikke)."""

    _CONSTANT_ATTRIBUTES = {
        Metering.AttributeDefs.divisor.id: ENERGY_DIVISOR,
        Metering.AttributeDefs.multiplier.id: ENERGY_MULTIPLIER,
    }


# --------------------------------------------------------------------------------------
# Quirk
# --------------------------------------------------------------------------------------

_TH_ID = Thermostat.cluster_id
A = TouchThermostatCluster.AttributeDefs
_STATUS_REPORTING = ReportingConfig(min_interval=0, max_interval=900, reportable_change=1)


def _builder() -> QuirkBuilder:
    builder = QuirkBuilder(NAMRON_MANUFACTURERS[0], TOUCH_MODELS[0])
    for manufacturer in NAMRON_MANUFACTURERS:
        for model in TOUCH_MODELS:
            if (manufacturer, model) != (NAMRON_MANUFACTURERS[0], TOUCH_MODELS[0]):
                builder = builder.applies_to(manufacturer, model)
    return builder


namron_touch_thermostat = (
    _builder()
    .friendly_name(manufacturer="Namron", model="Zigbee Touch termostat")
    .replaces(TouchThermostatCluster)
    .replaces(TouchMetering)
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=Metering.cluster_id,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
    )
    # --- Status ---
    # Temperaturen termostaten regulerer etter (følger styringstypen). Egen sensor for
    # langtidsstatistikk i Innsikt, som på de andre termostatene.
    .sensor(
        A.local_temperature.name,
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
        A.room_temperature.name,
        _TH_ID,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfTemperature.CELSIUS,
        attribute_converter=temperature_celsius,
        initially_disabled=True,
        translation_key="room_temperature",
        fallback_name="Romtemperatur",
    )
    .sensor(
        A.floor_temperature.name,
        _TH_ID,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfTemperature.CELSIUS,
        attribute_converter=temperature_celsius,
        reporting_config=ReportingConfig(
            min_interval=30, max_interval=900, reportable_change=25
        ),
        translation_key="floor_temperature",
        fallback_name="Gulvtemperatur",
    )
    .binary_sensor(
        A.away.name,
        _TH_ID,
        attribute_converter=is_away,
        reporting_config=_STATUS_REPORTING,
        translation_key="away_mode",
        fallback_name="Borte-modus",
    )
    .enum(
        A.control_type.name,
        TouchControlType,
        _TH_ID,
        entity_platform=EntityPlatform.SENSOR,
        entity_type=EntityType.DIAGNOSTIC,
        reporting_config=_STATUS_REPORTING,
        translation_key="control_type",
        fallback_name="Styringstype",
    )
    # --- Innstillinger ---
    .number(
        A.hysteresis.name,
        _TH_ID,
        min_value=0.5,
        max_value=5.0,
        step=0.1,
        multiplier=0.1,
        unit=UnitOfTemperature.CELSIUS,
        translation_key="hysteresis",
        fallback_name="Hysterese",
    )
)
namron_touch_thermostat.add_to_registry()
