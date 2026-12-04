"""Namron Zigbee panelovn 400/600/800/1000 W, 5401392-5401399.

5401392/96 = 400 W, 5401393/97 = 600 W, 5401394/98 = 800 W, 5401395/99 = 1000 W (to farger
per effekt). Sunricher-firmware (ZG9093A), endepunkt 1 (HA-termostat 0x0301).

Kilder: Homey-driveren `drivers/540139x` (Namron_Homey) med interview av 5401398
(`drivers/5401394/interview.json`, sw 6.10.3.0) og Z2M `namron.ts` (540139X).

Ovnen er standard ZCL for termostat (0x0201), effekt (0x0B04) og energi (0x0702), så ZHA
lager klimakort, effekt, strøm, spenning og energi selv. Quirken legger til:

1. Settpunktområde 5-35 °C. Ovnen har ingen grenseattributter (0x0003-0x0006, 0x0015/16),
   så ZHA ville falt tilbake til 7-30 °C. Grensene og Control Sequence (kun varme) er
   konstanter i quirken, ikke lest fra enheten.
2. Sunricher-private attributter (produsentkode 0x1224, ikke nodens egen): vindu åpent,
   åpent vindu-deteksjon, overoppheting, hysterese, skjermlysstyrke, skjerm av automatisk
   og modus etter strømbrudd.
3. Barnesikring som bryter. ZHA lager ellers en nedtrekksliste med Lock1-Lock4, men ovnen
   bruker bare 0 (av) og 1 (på).
4. Målt temperatur som egen sensor (langtidsstatistikk i Innsikt, se 4512795-quirken).

Fjernet fordi ovnen ikke har attributtene (interview): min/maks settpunktgrense, varmebehov
(0x0008) og kilde for settpunktendring (0x0030/0x0032).

Utelatt med vilje:
- Ukeprogram og Auto-modus. Ukeprogram tas i API Gateway; ZHA viser bare Av/Varme.
- Tidssynk (Time-cluster 0x000A). Trengs bare for ovnens eget ukeprogram.

TODO (verifiser på enhet, ingen testenhet tilgjengelig 2026-12-04):
- Modus etter strømbrudd (0x1004): Homey bruker 0 = siste modus, 1 = manuell. Z2M sier
  motsatt (0 = manuell, 1 = siste). Quirken følger Homey.
- Hysterese: Homey tillater 0,5-5,0 °C, Z2M 0,5-2,0 °C. Quirken følger Homey.
- Effekt/energi-skalering: interview viser divisor 10 for effekt og energi, 1000 for strøm.
  ZHA leser dette selv; sjekk at 800 W-ovnen viser ~800 W og ikke 8000 W. (Homey, som
  leser samme divisor, viser 568,8 W på en 600 W-ovn - 2026-12-04.)
- Temperaturforskyvning: ZHA sin standard (±2,5 °C). Homey tillater ±4,9 °C.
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

NAMRON_MANUFACTURERS: Final = (
    "NAMRON AS",
    "Namron AS",
    "NAMRON  AS",
    "NAMRON As",
    "Namron As",
    "namron as",
)

# (modell, effekt) - to fargevarianter per effekt
PANEL_HEATER_MODELS: Final = (
    ("5401392", 400),
    ("5401396", 400),
    ("5401393", 600),
    ("5401397", 600),
    ("5401394", 800),
    ("5401398", 800),
    ("5401395", 1000),
    ("5401399", 1000),
)

# Sunricher sin produsentkode. Ovnen oppgir Namron sin node, men de private attributtene
# krever 0x1224 (Homey og Z2M bruker begge denne).
SUNRICHER_MANUFACTURER_CODE: Final = 0x1224

# Settpunktområde fra Homey/Z2M (0,01 °C)
MIN_SETPOINT: Final = 500
MAX_SETPOINT: Final = 3500


class NamronPowerUpStatus(t.enum8):
    """Modus etter strømbrudd (0x1004). Rekkefølge fra Homey, se TODO i modul-docstring."""

    Siste_modus = 0x00
    Manuell = 0x01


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


class NamronPanelHeaterThermostat(CustomCluster, Thermostat):
    """Termostat med faste settpunktgrenser og Sunricher-private attributter."""

    _CONSTANT_ATTRIBUTES = {
        Thermostat.AttributeDefs.abs_min_heat_setpoint_limit.id: MIN_SETPOINT,
        Thermostat.AttributeDefs.abs_max_heat_setpoint_limit.id: MAX_SETPOINT,
        Thermostat.AttributeDefs.ctrl_sequence_of_oper.id: (
            ControlSequenceOfOperation.Heating_Only
        ),
    }

    class AttributeDefs(Thermostat.AttributeDefs):
        # 1-7. Enum på lufta, men en tallverdi i praksis.
        display_brightness: Final = _private(0x1000, t.uint8_t, DataTypeId.enum8)
        display_auto_off: Final = _private(0x1001, t.uint8_t, DataTypeId.enum8)
        power_up_status: Final = _private(0x1004, NamronPowerUpStatus)
        window_open_check: Final = _private(0x1009, t.uint8_t, DataTypeId.enum8)
        # 0,1 °C
        hysteresis: Final = _private(0x100A, t.uint8_t)
        window_open: Final = _private(0x100B, t.uint8_t, DataTypeId.enum8)
        internal_overheat: Final = _private(0x2002, NamronOverheat)


class NamronPanelHeaterUserInterface(CustomCluster, UserInterface):
    """Keypad Lockout brukes som barnesikring: 0 = av, 1 = på."""


def is_overheated(value) -> bool | None:
    """Overoppheting (nivå 1 eller 2) som alarm. None = ukjent."""
    if value is None:
        return None
    return int(value) != NamronOverheat.Ingen


_TH_ID = NamronPanelHeaterThermostat.cluster_id
_UI_ID = NamronPanelHeaterUserInterface.cluster_id
A = NamronPanelHeaterThermostat.AttributeDefs
_STATUS_REPORTING = ReportingConfig(min_interval=0, max_interval=900, reportable_change=1)


def _builder() -> QuirkBuilder:
    first_model = PANEL_HEATER_MODELS[0][0]
    builder = QuirkBuilder(NAMRON_MANUFACTURERS[0], first_model)
    for manufacturer in NAMRON_MANUFACTURERS:
        for model, _watt in PANEL_HEATER_MODELS:
            if (manufacturer, model) != (NAMRON_MANUFACTURERS[0], first_model):
                builder = builder.applies_to(manufacturer, model)
    return builder


namron_panel_heater = (
    _builder()
    .friendly_name(manufacturer="Namron", model="Zigbee panelovn")
    .replaces(NamronPanelHeaterThermostat)
    .replaces(NamronPanelHeaterUserInterface)
    # Attributter ovnen ikke har (interview 5401398)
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
    # Lock1-Lock4-listen erstattes av bryteren «Barnesikring» under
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
        translation_key="namron_window_detection",
        fallback_name="Åpent vindu-deteksjon",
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
        NamronPowerUpStatus,
        _TH_ID,
        translation_key="power_up_status",
        fallback_name="Modus etter strømbrudd",
    )
    .number(
        A.display_brightness.name,
        _TH_ID,
        min_value=1,
        max_value=7,
        step=1,
        translation_key="display_brightness",
        fallback_name="Skjermlysstyrke",
    )
    .switch(
        A.display_auto_off.name,
        _TH_ID,
        translation_key="display_auto_off",
        fallback_name="Skjerm slukkes automatisk",
    )
)
namron_panel_heater.add_to_registry()
