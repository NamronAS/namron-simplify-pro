"""Namron Zigbee smartplugg 16A (4512766 / 4512767) og 16A IP44 (4512789).

Kilde: Homey-driverne `451276x` og `4512789` (Namron_Homey) og Z2M (`namron.ts`).
Ikke verifisert på enhet ennå - signaturen under er hentet fra Homey-driverens
endepunktliste (Homey matcher bare når enheten har alle listede clustre):

    endepunkt 1: Basic, Device Temperature, On/Off, Poll Control,
                 Electrical Measurement, Simple Metering

Alt er standard ZCL, så ZHA lager entitetene selv:
- On/Off + «Oppstartsoppførsel» (StartUpOnOff 0x4003 - det Homey kaller `start_up_on_off`)
- effekt, spenning, strøm (Electrical Measurement) og energi (Metering)
- enhetstemperatur (diagnostikk). Z2M skalerer 4512789 med /100, som er det ZHA gjør.

Quirken gir bare produktnavn og norsk navn på energisensoren (samme som 4512792).

Bevisst utelatt: Homey sin `ac_alarm`/`device_temperature_alarm` leser *alarmmaskene*
(`acAlarmsMask`, `deviceTempAlarmMask`) - det er hvilke alarmer som er aktivert, ikke om en
alarm er utløst. Ekte overlast-/temperaturalarmer kommer via Alarms-clusteret og må
verifiseres på enhet før de eksponeres.

TODO: verifiser signatur og måleskalering (energi, effekt, strøm) med kjent last.
TODO: sjekk om 4512766/67 har ekte enhetstemperatur (Z2M eksponerer den bare for 4512789).
"""

from __future__ import annotations

from zigpy.zcl.clusters.smartenergy import Metering

from zhaquirks.builder import QuirkBuilder

NAMRON_MANUFACTURER = "Namron AS"


def _plug(model: str, name: str, *more_models: str) -> QuirkBuilder:
    builder = QuirkBuilder(NAMRON_MANUFACTURER, model)
    for other in more_models:
        builder = builder.applies_to(NAMRON_MANUFACTURER, other)
    return builder.friendly_name(manufacturer="Namron", model=name).change_entity_metadata(
        endpoint_id=1,
        cluster_id=Metering.cluster_id,
        unique_id_suffix="summation_delivered",
        new_translation_key="namron_summation_delivered",
        new_fallback_name="Energiforbruk",
    )


namron_plug = _plug("4512766", "Zigbee smartplugg 16A", "4512767")
namron_plug.add_to_registry()
namron_plug_ip44 = _plug("4512789", "Zigbee smartplugg 16A IP44")
namron_plug_ip44.add_to_registry()
