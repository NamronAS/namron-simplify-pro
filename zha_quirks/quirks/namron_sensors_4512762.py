"""Namron Zigbee-sensorer: dør/vindu (4512762), bevegelse (4512763), vannlekkasje (4512764)
og temperatur/fuktighet (4512765).

Kilde: Homey-driverne med samme navn (Namron_Homey) og Z2M (`namron.ts`). Ikke verifisert
på enhet ennå - alt under bygger på Homey-driverens endepunktliste (Homey matcher bare når
enheten har alle listede clustre) og på hva Homey og Z2M faktisk bruker.

Sensorene er standard ZCL (IAS Zone, Power Configuration, Temperature/Humidity), så ZHA
lager hovedentitetene selv. Quirken retter tre ting:

1. **Overflødige clustre.** 4512762, 4512763 og 4512765 deler en fellesfirmware som oppgir
   Binary Input/Output, Temperature, Humidity, Occupancy (og Illuminance på 4512763) - også
   der sensoren ikke har noen slik føler. Verken Homey eller Z2M bruker dem. Uten quirk lager
   ZHA entiteter av dem, og en dørsensor med «temperatur» klassifiseres som `sensor` i stedet
   for `alarm_sensor` i gatewayen. Clustrene fjernes (no-op hvis enheten ikke har dem).
2. **Sabotasje (tamper).** ZHA bruker bare alarmbitene i IAS `zone_status`. Bit 2 (Tamper)
   eksponeres som egen diagnostikk-binærsensor for dør- og bevegelsessensoren, slik Homey gjør.
3. **Bevegelse som ikke nullstilles.** Homey nullstiller bevegelse med egen timer, som tyder på
   at sensoren ikke alltid sender «ingen bevegelse». Bevegelsessensoren får derfor en
   selvnullstilling `MOTION_RESET_S` etter siste deteksjon. Sender sensoren selv «ingen
   bevegelse», avbrytes timeren - da er quirken uten effekt.

4. **Siste bevegelse.** Bevegelsessensoren får diagnostikk-sensoren `last_motion`
   (HA `timestamp`): tidspunktet for siste deteksjon, som appen viser som «for 12 s siden».

I tillegg filtreres 4512765 sin ugyldige temperatur (-100,00 °C), som Homey også forkaster.

4512763 har ingen lysmåling (bekreftet av produkteier 2026-12-02) - Illuminance fjernes.

TODO: verifiser på enhet at de øvrige fjernede clustrene faktisk er tomme.
TODO: verifiser batteriprosent på 4512763 - Homey fjernet `measure_battery` pga. upresise
verdier, og Z2M eksponerer ikke batteri for den.
TODO: avklar om sensoren sender «ingen bevegelse» selv, og om nullstillingstiden bør bli en
innstilling i appen (Homey: 60-86400 s, standard 300 s).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import time
from typing import Any, Final

import zigpy.types as t
from zigpy.zcl.clusters.general import BinaryInput, BinaryOutput, LevelControl
from zigpy.zcl.clusters.measurement import (
    IlluminanceMeasurement,
    OccupancySensing,
    RelativeHumidity,
    TemperatureMeasurement,
)
from zigpy.zcl.clusters.security import IasZone
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import BinarySensorDeviceClass, EntityType, QuirkBuilder, SensorDeviceClass
from zhaquirks.clusters import CustomCluster

# Homey-driverne matcher alle disse skrivemåtene - firmwaren har vært levert med flere.
NAMRON_MANUFACTURERS: Final = (
    "Namron AS",
    "NAMRON AS",
    "NAMRON  AS",
    "NAMRON As",
    "Namron As",
    "namron as",
)

# Sekunder etter siste deteksjon før bevegelse nullstilles. Sensoren har ~60 s blindtid
# mellom deteksjoner, så verdien må være større enn det for ikke å blafre ved vedvarende
# bevegelse. «Ingen bevegelse på X min» hører hjemme i automasjonen, ikke her.
MOTION_RESET_S: Final = 120

ZONE_STATUS_ID: Final = IasZone.AttributeDefs.zone_status.id
# Virtuell: unix-tid (s) for siste deteksjon. Lagres i zigpy sin attributtcache, så den
# overlever omstart (cachen lastes direkte, ikke via `_update_attribute`).
LAST_MOTION_ID: Final = 0xFE30
ALARM_BITS: Final = int(IasZone.ZoneStatus.Alarm_1 | IasZone.ZoneStatus.Alarm_2)
TAMPER_BIT: Final = int(IasZone.ZoneStatus.Tamper)

TEMPERATURE_ID: Final = TemperatureMeasurement.AttributeDefs.measured_value.id
# -100,00 °C (Homey forkaster den) og ZCL sin «ugyldig»-verdi 0x8000.
INVALID_TEMPERATURES: Final = frozenset({-10000, -32768})

# Clustre fellesfirmwaren oppgir uten å ha følere for dem.
_PHANTOM_COMMON: Final = (
    BinaryInput.cluster_id,
    BinaryOutput.cluster_id,
    OccupancySensing.cluster_id,
)
_PHANTOM_CLIMATE: Final = (TemperatureMeasurement.cluster_id, RelativeHumidity.cluster_id)


def _attr_id(attrid: int | ZCLAttributeDef) -> int:
    return attrid.id if isinstance(attrid, ZCLAttributeDef) else int(attrid)


def is_tampered(zone_status: Any) -> bool:
    """Sabotasjebit i IAS `zone_status` (lokket er åpnet / sensoren er tatt ned)."""
    return bool(int(zone_status) & TAMPER_BIT)


def last_motion_time(raw: Any) -> datetime | None:
    """Sensorverdi (HA `timestamp`) for `last_motion`."""
    if raw is None or int(raw) <= 0:
        return None
    return datetime.fromtimestamp(int(raw), tz=UTC)


class NamronMotionZone(CustomCluster, IasZone):
    """IAS Zone som nullstiller bevegelse `reset_s` sekunder etter siste deteksjon, og
    husker tidspunktet for siste deteksjon i `last_motion`.

    Hekter seg på `_update_attribute`, så både statusmeldinger (ZHA speiler dem inn i
    `zone_status`) og attributtrapporter fanges. Ved nullstilling beholdes de andre bitene
    (sabotasje, batteri) - bare alarmbitene slås av.

    `last_motion` oppdateres ved *hver* deteksjon - også når bevegelse allerede er på. Da
    endrer ikke HA-entiteten tilstand, så `last_changed` i HA kan ikke brukes til dette.
    """

    reset_s: int = MOTION_RESET_S

    class AttributeDefs(IasZone.AttributeDefs):
        last_motion: Final = ZCLAttributeDef(id=LAST_MOTION_ID, type=t.uint32_t, access="r")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._reset_handle: asyncio.TimerHandle | None = None

    def _cancel_reset(self) -> None:
        if self._reset_handle is not None:
            self._reset_handle.cancel()
            self._reset_handle = None

    def _reset_motion(self) -> None:
        self._reset_handle = None
        current = self.get(ZONE_STATUS_ID)
        if current is None or not int(current) & ALARM_BITS:
            return
        self.debug("Nullstiller bevegelse etter %s s uten ny deteksjon", self.reset_s)
        self._update_attribute(ZONE_STATUS_ID, IasZone.ZoneStatus(int(current) & ~ALARM_BITS))

    def _update_attribute(self, attrid: int | ZCLAttributeDef, value: Any) -> None:
        super()._update_attribute(attrid, value)
        if _attr_id(attrid) != ZONE_STATUS_ID or value is None:
            return
        self._cancel_reset()
        if not int(value) & ALARM_BITS:
            return  # sensoren meldte selv «ingen bevegelse»
        super()._update_attribute(LAST_MOTION_ID, t.uint32_t(int(time.time())))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # ingen event-loop (f.eks. ved lasting av cache utenfor HA)
        self._reset_handle = loop.call_later(self.reset_s, self._reset_motion)


class NamronTemperature(CustomCluster, TemperatureMeasurement):
    """Forkaster sensorens ugyldig-verdi i stedet for å vise -100 °C."""

    def _update_attribute(self, attrid: int | ZCLAttributeDef, value: Any) -> None:
        if _attr_id(attrid) == TEMPERATURE_ID and value is not None and int(value) in INVALID_TEMPERATURES:
            self.debug("Forkaster ugyldig temperatur %s", value)
            return
        super()._update_attribute(attrid, value)


def _sensor(model: str, name: str) -> QuirkBuilder:
    builder = QuirkBuilder(NAMRON_MANUFACTURERS[0], model)
    for manufacturer in NAMRON_MANUFACTURERS[1:]:
        builder = builder.applies_to(manufacturer, model)
    return builder.friendly_name(manufacturer="Namron", model=name)


def _removes(builder: QuirkBuilder, *cluster_ids: int) -> QuirkBuilder:
    for cluster_id in cluster_ids:
        builder = builder.removes(cluster_id)
    return builder


def _tamper(builder: QuirkBuilder) -> QuirkBuilder:
    return builder.binary_sensor(
        IasZone.AttributeDefs.zone_status.name,
        IasZone.cluster_id,
        entity_type=EntityType.DIAGNOSTIC,
        device_class=BinarySensorDeviceClass.TAMPER,
        attribute_converter=is_tampered,
        unique_id_suffix="tamper",
        translation_key="tamper",
        fallback_name="Sabotasje",
    )


# Dør/vindu: IAS Zone (contact) + batteri.
namron_door_sensor = _tamper(
    _removes(_sensor("4512762", "Zigbee dør-/vindussensor"), *_PHANTOM_COMMON, *_PHANTOM_CLIMATE)
)
namron_door_sensor.add_to_registry()

# Bevegelse: IAS Zone (motion) + batteri. Illuminance fjernes også (se TODO over).
namron_motion_sensor = _tamper(
    _removes(
        _sensor("4512763", "Zigbee bevegelsessensor"),
        *_PHANTOM_COMMON,
        *_PHANTOM_CLIMATE,
        IlluminanceMeasurement.cluster_id,
    ).replaces(NamronMotionZone)
).sensor(
    NamronMotionZone.AttributeDefs.last_motion.name,
    IasZone.cluster_id,
    # Diagnostikk, ikke hovedentitet: ellers ville gatewayen klassifisert sensoren som
    # `sensor` (tidsstempel) i stedet for `alarm_sensor` (bevegelse).
    entity_type=EntityType.DIAGNOSTIC,
    device_class=SensorDeviceClass.TIMESTAMP,
    attribute_converter=last_motion_time,
    unique_id_suffix="last_motion",
    translation_key="last_motion",
    fallback_name="Siste bevegelse",
)
namron_motion_sensor.add_to_registry()

# Vannlekkasje: bare Power Configuration + IAS Zone (moisture) - ingen ekstra clustre.
namron_leak_sensor = _sensor("4512764", "Zigbee vannlekkasjesensor")
namron_leak_sensor.add_to_registry()

# Temperatur/fuktighet: Temperature + Humidity er ekte. LevelControl uten On/Off gir ingen
# mening på en sensor.
namron_climate_sensor = _removes(
    _sensor("4512765", "Zigbee temperatur- og fuktighetssensor"),
    *_PHANTOM_COMMON,
    LevelControl.cluster_id,
).replaces(NamronTemperature)
namron_climate_sensor.add_to_registry()
