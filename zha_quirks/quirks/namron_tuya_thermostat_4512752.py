"""Namron Zigbee BeTouch termostat 16A 2.0 - 4512752/4512753 (Tuya TS0601).

Kilde er Homey-driveren `drivers/4512752_53` + `lib/TuyaThermostatDevice.ts` (Namron sin
offisielle driver). Ingen testenhet (2026-12-04).

Fingeravtrykk (som Homey): `_TZE200_meax51yr` (interview.json) og `_TZE204_p3lqqy2r`
(interview.white.json, hvit variant). Upstream zha-quirks har en generisk quirk for bare
`_TZE204_p3lqqy2r` (`zhaquirks/tuya/tuya_thermostat.py`). Denne quirken lastes som
custom quirk etter upstream og vinner (sist registrerte quirk brukes), og dekker begge.

Avvik fra upstream, der Homey er fasit:
- Målt temperatur følger følertypen (DP 102): Gulv gir gulvføleren (DP 101), ellers
  romføleren (DP 24). Upstream bruker alltid DP 24.
- 1000, 0x8000 og 0xFFFF er «ingen verdi» (frakoblet føler), ikke 10/327/655 °C.
- Regulatorperiode (DP 109) er 30/60/90/120 min. Upstream har 15/30/45/60/90.
- DP 107 er overtemperaturvern for gulv (20-95 °C), ikke maks settpunkt. Upstream setter
  den som `max_heat_setpoint_limit`, som gir klimakort opp til 95 °C. Her er settpunktet
  låst til 5-35 °C, hele grader (som Homey).
- Effektregulator (DP 108 = 0) og nivå (DP 110, 5-100 %, steg 5) bruker samme
  translation_key som de andre Namron-termostatene (`namron_control_mode` = Effektregulator
  og `regulator_percentage`), så API Gateway viser %-velgeren uten endringer.
- Modus (DP 2) Manuell/Hjem/Borte (`work_mode`, som T500). Homey kan bare sette 0-2, og
  ukjente verdier (3 = Auto) vises som Manuell.

Utelatt med vilje (ikke i Homey): kalibrering (DP 28), hysterese (DP 103), ukeprogram
(DP 105), åpent vindu (DP 106), overtemperaturvern (DP 107) og serienummer (DP 199).

TODO (verifiser på enhet):
- At `_TZE200_meax51yr` sender samme DP-er som `_TZE204_p3lqqy2r` (Homey behandler dem likt).
- At tidssynk via Tuya-clusterets set_time-forespørsel er nok (Homey sender i tillegg tid
  med jevne mellomrom).
"""

from __future__ import annotations

import logging
from typing import Any, Final

import zigpy.types as t
from zigpy.zcl.clusters.hvac import RunningState, Thermostat
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import (
    EntityType,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfTemperature,
)
from zhaquirks.tuya.builder import TuyaQuirkBuilder
from zhaquirks.tuya.tuya_thermostat import TuyaThermostat

_LOGGER = logging.getLogger(__name__)

TUYA_MANUFACTURERS: Final = ("_TZE200_meax51yr", "_TZE204_p3lqqy2r")
TUYA_MODEL: Final = "TS0601"

INVALID_TEMPERATURES: Final = frozenset({1000, 0x8000, 0xFFFF})
SETPOINT_RANGE: Final = (5, 35)

AIR_TEMPERATURE_ID: Final = 0xFE01
FLOOR_TEMPERATURE_ID: Final = 0xFE02
SENSOR_TYPE_ID: Final = 0xFE03
VIRTUAL_CONTROL_MODE_ID: Final = 0xFE41
REGULATOR_PERIOD_ID: Final = 0xFE42
REGULATOR_PERCENTAGE_ID: Final = 0xFE43
WORK_MODE_ID: Final = 0xFE44


class TuyaSensorType(t.enum8):
    """Følertype (DP 102)."""

    Rom = 0x00
    Gulv = 0x01
    Rom_og_gulv = 0x02


class TuyaControlMode(t.enum8):
    """DP 108. Samme navn som de andre Namron-termostatene (API Gateway leser dem)."""

    Effektregulator = 0x00
    Termostat = 0x01


class TuyaRegulatorPeriod(t.enum8):
    """DP 109 (Homey: 0 = 30, 1 = 60, 2 = 90, 3 = 120 min)."""

    _30_min = 0x00
    _60_min = 0x01
    _90_min = 0x02
    _120_min = 0x03


class TuyaWorkMode(t.enum8):
    """DP 2 (Homey setter 0-2)."""

    Manuell = 0x00
    Hjem = 0x01
    Borte = 0x02


def temperature_from_dp(value: Any) -> int | None:
    """Hele °C fra Tuya til 0,01 °C. Frakoblet føler gir None (som Homey)."""
    if value is None or int(value) in INVALID_TEMPERATURES:
        return None
    return int(value) * 100


def setpoint_to_dp(value: Any) -> int:
    """0,01 °C til hele grader, 5-35 (som Homey)."""
    low, high = SETPOINT_RANGE
    return max(low, min(high, round(int(value) / 100)))


def work_mode_from_dp(value: Any) -> TuyaWorkMode:
    # zigpy-enum lager «undefined_0x03» i stedet for å feile, så sjekk eksplisitt
    raw = int(value)
    if raw in (m.value for m in (TuyaWorkMode.Manuell, TuyaWorkMode.Hjem, TuyaWorkMode.Borte)):
        return TuyaWorkMode(raw)
    return TuyaWorkMode.Manuell


def measured_temperature(sensor: Any, air: Any, floor: Any) -> Any:
    """Homey `isFloorSensorMode`: bare Gulv bruker gulvføleren."""
    return floor if sensor == TuyaSensorType.Gulv else air


class NamronTuyaThermostat(TuyaThermostat):
    """Tuya-termostat med Namron-oppførsel (se modul-docstring)."""

    _CONSTANT_ATTRIBUTES = {
        **TuyaThermostat._CONSTANT_ATTRIBUTES,
        Thermostat.AttributeDefs.min_heat_setpoint_limit.id: SETPOINT_RANGE[0] * 100,
        Thermostat.AttributeDefs.max_heat_setpoint_limit.id: SETPOINT_RANGE[1] * 100,
        Thermostat.AttributeDefs.abs_min_heat_setpoint_limit.id: SETPOINT_RANGE[0] * 100,
        Thermostat.AttributeDefs.abs_max_heat_setpoint_limit.id: SETPOINT_RANGE[1] * 100,
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        air_temperature: Final = ZCLAttributeDef(
            id=AIR_TEMPERATURE_ID, type=t.int16s, access="rp"
        )
        floor_temperature: Final = ZCLAttributeDef(
            id=FLOOR_TEMPERATURE_ID, type=t.int16s, access="rp"
        )
        sensor_type: Final = ZCLAttributeDef(
            id=SENSOR_TYPE_ID, type=TuyaSensorType, access="rwp"
        )
        control_mode: Final = ZCLAttributeDef(
            id=VIRTUAL_CONTROL_MODE_ID, type=TuyaControlMode, access="rwp"
        )
        regulator_period: Final = ZCLAttributeDef(
            id=REGULATOR_PERIOD_ID, type=TuyaRegulatorPeriod, access="rwp"
        )
        regulator_percentage: Final = ZCLAttributeDef(
            id=REGULATOR_PERCENTAGE_ID, type=t.uint8_t, access="rwp"
        )
        work_mode: Final = ZCLAttributeDef(id=WORK_MODE_ID, type=TuyaWorkMode, access="rwp")

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if attrid in (AIR_TEMPERATURE_ID, FLOOR_TEMPERATURE_ID, SENSOR_TYPE_ID):
            super()._update_attribute(
                Thermostat.AttributeDefs.local_temperature.id,
                measured_temperature(
                    self.get(SENSOR_TYPE_ID),
                    self.get(AIR_TEMPERATURE_ID),
                    self.get(FLOOR_TEMPERATURE_ID),
                ),
            )


_TH = NamronTuyaThermostat.ep_attribute
_TH_ID = Thermostat.cluster_id
A = NamronTuyaThermostat.AttributeDefs


def _builder() -> TuyaQuirkBuilder:
    builder = TuyaQuirkBuilder(TUYA_MANUFACTURERS[0], TUYA_MODEL)
    for manufacturer in TUYA_MANUFACTURERS[1:]:
        builder = builder.applies_to(manufacturer, TUYA_MODEL)
    return builder


namron_tuya_thermostat = (
    _builder()
    .friendly_name(manufacturer="Namron", model="BeTouch termostat 4512752/53")
    .tuya_dp(
        dp_id=1,
        ep_attribute=_TH,
        attribute_name=A.system_mode.name,
        converter=lambda x: Thermostat.SystemMode.Heat if x else Thermostat.SystemMode.Off,
        dp_converter=lambda x: x == Thermostat.SystemMode.Heat,
    )
    .tuya_dp(
        dp_id=2,
        ep_attribute=_TH,
        attribute_name=A.work_mode.name,
        converter=work_mode_from_dp,
    )
    .tuya_dp(
        dp_id=16,
        ep_attribute=_TH,
        attribute_name=A.occupied_heating_setpoint.name,
        converter=lambda x: int(x) * 100,
        dp_converter=setpoint_to_dp,
    )
    .tuya_dp(
        dp_id=24,
        ep_attribute=_TH,
        attribute_name=A.air_temperature.name,
        converter=temperature_from_dp,
    )
    .tuya_switch(
        dp_id=30,
        attribute_name="child_lock",
        translation_key="child_lock",
        fallback_name="Barnesikring",
    )
    .tuya_dp(
        dp_id=101,
        ep_attribute=_TH,
        attribute_name=A.floor_temperature.name,
        converter=temperature_from_dp,
    )
    .tuya_dp(
        dp_id=102,
        ep_attribute=_TH,
        attribute_name=A.sensor_type.name,
        converter=lambda x: TuyaSensorType(int(x)),
    )
    .tuya_dp(
        dp_id=104,
        ep_attribute=_TH,
        attribute_name=A.running_state.name,
        converter=lambda x: RunningState.Heat_State_On if x else RunningState.Idle,
    )
    .tuya_dp(
        dp_id=108,
        ep_attribute=_TH,
        attribute_name=A.control_mode.name,
        converter=lambda x: TuyaControlMode(int(x)),
    )
    .tuya_dp(
        dp_id=109,
        ep_attribute=_TH,
        attribute_name=A.regulator_period.name,
        converter=lambda x: TuyaRegulatorPeriod(int(x)),
    )
    .tuya_dp(
        dp_id=110,
        ep_attribute=_TH,
        attribute_name=A.regulator_percentage.name,
        converter=int,
    )
    .adds(NamronTuyaThermostat)
    # --- Drift ---
    .enum(
        A.work_mode.name,
        TuyaWorkMode,
        _TH_ID,
        entity_type=EntityType.STANDARD,
        translation_key="work_mode",
        fallback_name="Arbeidsmodus",
    )
    .enum(
        A.control_mode.name,
        TuyaControlMode,
        _TH_ID,
        translation_key="namron_control_mode",
        fallback_name="Styremodus",
    )
    .number(
        A.regulator_percentage.name,
        _TH_ID,
        min_value=5,
        max_value=100,
        step=5,
        unit="%",
        translation_key="regulator_percentage",
        fallback_name="Effektregulator nivå",
    )
    .enum(
        A.regulator_period.name,
        TuyaRegulatorPeriod,
        _TH_ID,
        translation_key="regulator_period",
        fallback_name="Regulatorperiode",
    )
    .enum(
        A.sensor_type.name,
        TuyaSensorType,
        _TH_ID,
        translation_key="sensor_mode",
        fallback_name="Følertype",
    )
    # --- Status ---
    .sensor(
        A.air_temperature.name,
        _TH_ID,
        divisor=100,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfTemperature.CELSIUS,
        translation_key="room_temperature",
        fallback_name="Romtemperatur",
    )
    .sensor(
        A.floor_temperature.name,
        _TH_ID,
        divisor=100,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfTemperature.CELSIUS,
        translation_key="floor_temperature",
        fallback_name="Gulvtemperatur",
    )
    .tuya_sensor(
        dp_id=120,
        attribute_name="current",
        type=t.int16s,
        divisor=10,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfElectricCurrent.AMPERE,
        fallback_name="Strøm",
    )
    .tuya_sensor(
        dp_id=121,
        attribute_name="voltage",
        type=t.int16s,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfElectricPotential.VOLT,
        fallback_name="Spenning",
    )
    .tuya_sensor(
        dp_id=122,
        attribute_name="power",
        type=t.int32s,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        unit=UnitOfPower.WATT,
        fallback_name="Effekt",
    )
    .tuya_sensor(
        dp_id=123,
        attribute_name="energy",
        type=t.int32s,
        divisor=100,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        unit=UnitOfEnergy.KILO_WATT_HOUR,
        translation_key="namron_summation_delivered",
        fallback_name="Energiforbruk",
    )
    .skip_configuration()
)
namron_tuya_thermostat.add_to_registry()
