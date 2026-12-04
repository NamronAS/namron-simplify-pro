"""Namron Panel Heater PRO (Zigbee-termostat for panelovn), 4512776 (hvit) og 4512777 (sort).

Begge melder seg som modell «Panel Heater» (Basic 0x0005), ikke varenummeret.
Sunricher-firmware (ZG9092C), samme familie som panelovnene 5401392-99
(`namron_panel_heater_540139x.py`), men med PID-regulering og flere moduser.

Kilder: Homey-driveren `drivers/panel-heater` (Namron_Homey) og Z2M `namron.ts`
(4512776/4512777, lagt til feb. 2026). Ingen interview eller leverandørdokument.

Quirken gjør det samme som for 540139x (settpunkt 5-35 °C som konstanter, Sunricher-private
attributter med produsentkode 0x1224, barnesikring som bryter, temperatur som egen sensor),
og i tillegg:

- Energimåleren oppgir ikke divisor/multiplikator. Z2M setter dem fast til 10/1, og det gjør
  quirken også, ellers viser ZHA 10 ganger for høyt energiforbruk.
- Reguleringsmetode (PID eller hysterese), adaptiv forvarming og PID-parametre (Kp, Ki, Kd).
  PID-parametrene er avanserte og er skjult som standard.

Utelatt med vilje:
- Moduser utover Av/Varme (Auto, ECO, Frost, P1-P4 via 0x001C og 0x100D). Ukeprogram tas
  i API Gateway. Settes ECO på selve ovnen, rapporterer den System Mode Sleep.
- PIN-kode (0x100E/0x100F), programvalg (0x1003) og tidssynk.
- Skjermlysstyrke (0x1000): Z2M sier skrivebeskyttet, Homey skriver 1-5. Uklart, så utelatt.

TODO (verifiser på enhet - ingen testenhet, 2026-12-04):
- Polaritet: åpent vindu-deteksjon (0x1009) og adaptiv forvarming (0x100C) er 0 = PÅ,
  1 = AV her (Z2M PRO og Sunricher-manualen). Homey-driveren bruker motsatt, men arver bare
  den generiske definisjonen. Ikke-PRO (540139x) er testet til 0 = av.
- Modus etter strømbrudd (0x1004): rekkefølge fra Homey (0 = siste modus, 1 = manuell ...).
- Effekt (0x0B04): ZHA leser divisor selv. Sjekk at effekten er riktig størrelsesorden.
- PID-parametrenes rekkefølge: Kp 0x2006, Kd 0x2007, Ki 0x2008 (Z2M).
"""

from __future__ import annotations

from typing import Final

import zigpy.types as t
from zigpy.zcl.clusters.hvac import ControlSequenceOfOperation, Thermostat, UserInterface
from zigpy.zcl.clusters.smartenergy import Metering
from zigpy.zcl.foundation import DataTypeId, ZCLAttributeDef

from zhaquirks.builder import (
    BinarySensorDeviceClass,
    EntityType,
    QuirkBuilder,
    ReportingConfig,
    SensorDeviceClass,
    SensorStateClass,
    UnitOfTemperature,
)
from zhaquirks.clusters import CustomCluster

NAMRON_MANUFACTURERS: Final = ("NAMRON AS", "Namron AS")
PRO_MODEL: Final = "Panel Heater"

SUNRICHER_MANUFACTURER_CODE: Final = 0x1224

MIN_SETPOINT: Final = 500
MAX_SETPOINT: Final = 3500

# Energimåleren rapporterer i 0,1 kWh uten å oppgi skala (Z2M: divisor 10, multiplikator 1)
METERING_DIVISOR: Final = 10
METERING_MULTIPLIER: Final = 1

# Enum-verdier som betyr «på» / «av» for 0x1009 og 0x100C på PRO (se TODO)
PRO_ENABLED: Final = 0
PRO_DISABLED: Final = 1


class NamronProPowerUpStatus(t.enum8):
    """Modus etter strømbrudd (0x1004). Rekkefølge fra Homey, se TODO."""

    Siste_modus = 0x00
    Manuell = 0x01
    Auto = 0x02
    ECO = 0x03
    Frost = 0x04
    P1 = 0x05
    P2 = 0x06
    P3 = 0x07
    P4 = 0x08
    Av = 0x09


class NamronControlMethod(t.enum8):
    """Reguleringsmetode (0x2009)."""

    PID = 0x00
    Hysterese = 0x01


class NamronOverheat(t.enum8):
    """Intern overoppheting (0x2002)."""

    Ingen = 0x00
    Over_85C = 0x01
    Over_90C = 0x02


def _private(attr_id: int, attr_type, zcl_type: DataTypeId | None = None) -> ZCLAttributeDef:
    kwargs = {"zcl_type": zcl_type} if zcl_type is not None else {}
    return ZCLAttributeDef(
        id=attr_id,
        type=attr_type,
        manufacturer_code=SUNRICHER_MANUFACTURER_CODE,
        **kwargs,
    )


class NamronPanelHeaterProThermostat(CustomCluster, Thermostat):
    """Termostat med faste settpunktgrenser og Sunricher-private attributter."""

    _CONSTANT_ATTRIBUTES = {
        Thermostat.AttributeDefs.abs_min_heat_setpoint_limit.id: MIN_SETPOINT,
        Thermostat.AttributeDefs.abs_max_heat_setpoint_limit.id: MAX_SETPOINT,
        Thermostat.AttributeDefs.ctrl_sequence_of_oper.id: (
            ControlSequenceOfOperation.Heating_Only
        ),
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        display_auto_off: Final = _private(0x1001, t.uint8_t, DataTypeId.enum8)
        power_up_status: Final = _private(0x1004, NamronProPowerUpStatus)
        window_open_check: Final = _private(0x1009, t.uint8_t, DataTypeId.enum8)
        # 0,1 °C
        hysteresis: Final = _private(0x100A, t.uint8_t)
        window_open: Final = _private(0x100B, t.uint8_t, DataTypeId.enum8)
        adaptive_function: Final = _private(0x100C, t.uint8_t, DataTypeId.enum8)
        internal_overheat: Final = _private(0x2002, NamronOverheat)
        # 0,001 (0-1000 = 0,000-1,000)
        pid_kp: Final = _private(0x2006, t.uint16_t)
        pid_kd: Final = _private(0x2007, t.uint16_t)
        pid_ki: Final = _private(0x2008, t.uint16_t)
        control_method: Final = _private(0x2009, NamronControlMethod)


class NamronPanelHeaterProUserInterface(CustomCluster, UserInterface):
    """Keypad Lockout brukes som barnesikring: 0 = av, 1 = på."""


class NamronPanelHeaterProMetering(CustomCluster, Metering):
    """Energimåler uten egen skala - fast divisor 10 (0,1 kWh)."""

    _CONSTANT_ATTRIBUTES = {
        Metering.AttributeDefs.divisor.id: METERING_DIVISOR,
        Metering.AttributeDefs.multiplier.id: METERING_MULTIPLIER,
    }


def is_overheated(value) -> bool | None:
    """Overoppheting (nivå 1 eller 2) som alarm. None = ukjent."""
    if value is None:
        return None
    return int(value) != NamronOverheat.Ingen


_TH_ID = NamronPanelHeaterProThermostat.cluster_id
_UI_ID = NamronPanelHeaterProUserInterface.cluster_id
A = NamronPanelHeaterProThermostat.AttributeDefs
_STATUS_REPORTING = ReportingConfig(min_interval=0, max_interval=900, reportable_change=1)


def _pid_number(builder: QuirkBuilder, attribute: ZCLAttributeDef, key: str, name: str):
    return builder.number(
        attribute.name,
        _TH_ID,
        min_value=0,
        max_value=1,
        step=0.01,
        multiplier=0.001,
        initially_disabled=True,
        translation_key=key,
        fallback_name=name,
    )


namron_panel_heater_pro = (
    QuirkBuilder(NAMRON_MANUFACTURERS[0], PRO_MODEL)
    .applies_to(NAMRON_MANUFACTURERS[1], PRO_MODEL)
    .friendly_name(manufacturer="Namron", model="Panel Heater PRO")
    .replaces(NamronPanelHeaterProThermostat)
    .replaces(NamronPanelHeaterProUserInterface)
    .replaces(NamronPanelHeaterProMetering)
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="min_heat_setpoint_limit"
    )
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="max_heat_setpoint_limit"
    )
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="pi_heating_demand"
    )
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_TH_ID, unique_id_suffix="setpoint_change_source"
    )
    .prevent_default_entity_creation(
        endpoint_id=1,
        cluster_id=_TH_ID,
        unique_id_suffix="setpoint_change_source_timestamp",
    )
    .prevent_default_entity_creation(
        endpoint_id=1, cluster_id=_UI_ID, unique_id_suffix="keypad_lockout"
    )
    .change_entity_metadata(
        endpoint_id=1,
        cluster_id=Metering.cluster_id,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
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
        A.internal_overheat.name,
        _TH_ID,
        device_class=BinarySensorDeviceClass.HEAT,
        entity_type=EntityType.STANDARD,
        attribute_converter=is_overheated,
        reporting_config=_STATUS_REPORTING,
        unique_id_suffix="overheat",
        translation_key="overheat",
        fallback_name="Overoppheting",
    )
    # --- Innstillinger ---
    .switch(
        UserInterface.AttributeDefs.keypad_lockout.name,
        _UI_ID,
        translation_key="child_lock",
        fallback_name="Barnesikring",
    )
    .switch(
        A.window_open_check.name,
        _TH_ID,
        on_value=PRO_ENABLED,
        off_value=PRO_DISABLED,
        translation_key="namron_window_detection",
        fallback_name="Åpent vindu-deteksjon",
    )
    .switch(
        A.adaptive_function.name,
        _TH_ID,
        on_value=PRO_ENABLED,
        off_value=PRO_DISABLED,
        translation_key="adaptive_heating",
        fallback_name="Adaptiv forvarming",
    )
    .enum(
        A.control_method.name,
        NamronControlMethod,
        _TH_ID,
        translation_key="control_method",
        fallback_name="Reguleringsmetode",
    )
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
    .enum(
        A.power_up_status.name,
        NamronProPowerUpStatus,
        _TH_ID,
        translation_key="power_up_status",
        fallback_name="Modus etter strømbrudd",
    )
    .switch(
        A.display_auto_off.name,
        _TH_ID,
        translation_key="display_auto_off",
        fallback_name="Skjerm slukkes automatisk",
    )
)
_pid_number(namron_panel_heater_pro, A.pid_kp, "pid_kp", "PID Kp")
_pid_number(namron_panel_heater_pro, A.pid_ki, "pid_ki", "PID Ki")
_pid_number(namron_panel_heater_pro, A.pid_kd, "pid_kd", "PID Kd")
namron_panel_heater_pro.add_to_registry()
