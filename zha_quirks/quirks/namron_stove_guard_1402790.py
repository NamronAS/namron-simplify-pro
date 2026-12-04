"""Namron Zigbee komfyrvakt 1402790 (leverandør Brun Holding).

Kilde er Homey-driveren `drivers/1402790` (Namron sin offisielle driver) og to Homey-
intervjuer (`interview.json`: eldre fw «Brun Holding»/«Power Control Unit»,
`Interview2025.json`: «NAMRON AS»/«1402790»). Ingen testenhet (2026-12-04).

Standard-ZCL på endepunkt 1: On/Off (hovedrelé), Metering, Electrical Measurement,
Power Configuration (batteri i følerenheten) og Temperature Measurement. Ingen private
attributter. Quirken gjør det Homey-driveren gjør utover standard:

1. Kan bare slås AV fra app/automasjon. Homey avviser «på» («on_not_possible»). Komfyren
   skal slås på igjen lokalt på komfyrvakten. Quirken avviser på/toggle-kommandoer på
   endepunkt 1 med NOT_AUTHORIZED, så ZHA-bryteren gir feil i stedet for å sende dem.
2. Tørrkoking-alarm beregnes lokalt (enheten har den ikke): temperaturen (hele °C, som
   Homey) må ligge på eller over terskel (45-150 °C, standard 50) sammenhengende i
   tidsgrensen (30-150 min, standard 30). Faller temperaturen under terskel, nullstilles
   alarmen. Terskler er virtuelle attributter (lagres i ZHA sin attributtcache).
3. Temperaturen polles hvert minutt, hvert 10. sekund mens tørrkoke-tidtakeren går (som
   Homey). Z2M setter heller ikke opp rapportering for temperatur.
4. -32768 (ingen føler/ugyldig) blir «ukjent», ikke -327,68 °C.

Effekt (0x050B) er i W uten skalering (Homey og Z2M bruker 1/1). Enheten har ikke
divisor/multiplier for effekt, så de er låst til 1. Energi bruker enhetens egen
divisor (10) og multiplier (1), som Homey.

Endepunkt 2 (bare i nyere fw) har en egen On/Off som Z2M kaller «short_override». Homey
bruker det ikke, og betydningen er ukjent, så quirken skjuler det.

TODO (verifiser på enhet / avklar med Brun Holding):
- Hva endepunkt 2 (short override) gjør, og om det skal eksponeres.
- At enheten faktisk avviser/ignorerer «på» selv om den annonserer setOn (Homey sperrer
  det i driveren, ikke enheten) - quirken sperrer uansett.
- At temperaturen ikke rapporteres av seg selv (da kan pollingen bli sjeldnere).
- At virtuelle terskler overlever omstart av HA (attributtcachen i zigbee.db).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any, Final

import zigpy.types as t
from zigpy.typing import UNDEFINED
from zigpy.zcl import foundation
from zigpy.zcl.clusters.general import OnOff
from zigpy.zcl.clusters.homeautomation import ElectricalMeasurement
from zigpy.zcl.clusters.measurement import TemperatureMeasurement
from zigpy.zcl.foundation import ZCLAttributeDef

from zhaquirks.builder import (
    BinarySensorDeviceClass,
    EntityType,
    QuirkBuilder,
    UnitOfTemperature,
)
from zhaquirks.clusters import CustomCluster

_LOGGER = logging.getLogger(__name__)

STOVE_GUARD_MANUFACTURERS: Final = ("NAMRON AS", "Brun Holding")
STOVE_GUARD_MODELS: Final = ("1402790", "Power Control Unit")

INVALID_TEMPERATURE: Final = -32768

DRY_COOKING_TEMP_ID: Final = 0xFE00
DRY_COOKING_TIME_ID: Final = 0xFE01
DRY_COOKING_ID: Final = 0xFE02
VIRTUAL_IDS: Final = frozenset({DRY_COOKING_TEMP_ID, DRY_COOKING_TIME_ID, DRY_COOKING_ID})

# Homey: driver.settings.compose.json
DRY_COOKING_TEMP_DEFAULT: Final = 50
DRY_COOKING_TEMP_RANGE: Final = (45, 150)
DRY_COOKING_TIME_DEFAULT: Final = 30
DRY_COOKING_TIME_RANGE: Final = (30, 150)

POLL_INTERVAL: Final = 60.0
FAST_POLL_INTERVAL: Final = 10.0

_BLOCKED_ON_COMMANDS: Final = frozenset(
    {
        OnOff.ServerCommandDefs.on.id,
        OnOff.ServerCommandDefs.toggle.id,
        OnOff.ServerCommandDefs.on_with_recall_global_scene.id,
        OnOff.ServerCommandDefs.on_with_timed_off.id,
    }
)


def temperature_whole_degrees(raw: Any) -> int | None:
    """Rå 0,01 °C til hele grader, som Homey (Math.round). Ugyldig gir None."""
    if not isinstance(raw, int) or raw == INVALID_TEMPERATURE:
        return None
    return math.floor(raw / 100 + 0.5)


def _clamp(value: Any, bounds: tuple[int, int]) -> int:
    low, high = bounds
    return max(low, min(high, int(value)))


class StoveGuardOnOff(CustomCluster, OnOff):
    """Hovedreleet kan bare slås av fra app/automasjon (som Homey)."""

    async def command(self, command_id: int, *args, **kwargs) -> Any:
        if command_id in _BLOCKED_ON_COMMANDS:
            _LOGGER.info(
                "[%s] Komfyrvakten kan ikke slås på via Zigbee (kommando 0x%02X avvist)",
                self.endpoint.device.ieee,
                command_id,
            )
            return foundation.GENERAL_COMMANDS[
                foundation.GeneralCommand.Default_Response
            ].schema(command_id=command_id, status=foundation.Status.NOT_AUTHORIZED)
        return await super().command(command_id, *args, **kwargs)


class StoveGuardElectricalMeasurement(CustomCluster, ElectricalMeasurement):
    """Effekt i W uten skalering (enheten har ikke divisor/multiplier)."""

    _CONSTANT_ATTRIBUTES = {
        ElectricalMeasurement.AttributeDefs.ac_power_divisor.id: 1,
        ElectricalMeasurement.AttributeDefs.ac_power_multiplier.id: 1,
    }


class StoveGuardTemperature(CustomCluster, TemperatureMeasurement):
    """Temperatur med polling og lokal tørrkoking-alarm."""

    class AttributeDefs(TemperatureMeasurement.AttributeDefs):
        dry_cooking_temp_threshold: Final = ZCLAttributeDef(
            id=DRY_COOKING_TEMP_ID, type=t.uint8_t, access="rw"
        )
        dry_cooking_time_threshold: Final = ZCLAttributeDef(
            id=DRY_COOKING_TIME_ID, type=t.uint8_t, access="rw"
        )
        dry_cooking: Final = ZCLAttributeDef(id=DRY_COOKING_ID, type=t.Bool, access="r")

    _DEFAULTS: Final = {
        DRY_COOKING_TEMP_ID: DRY_COOKING_TEMP_DEFAULT,
        DRY_COOKING_TIME_ID: DRY_COOKING_TIME_DEFAULT,
        DRY_COOKING_ID: False,
    }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._dry_start: float | None = None
        self._dry_handle: asyncio.TimerHandle | None = None
        self._poll_handle: asyncio.TimerHandle | None = None
        self._schedule_poll(POLL_INTERVAL)

    # --- Verdier ------------------------------------------------------------------

    def get(self, key: int | str, default: Any = None) -> Any:
        value = super().get(key, default)
        if value is None:
            attr_id = self._virtual_id(key)
            if attr_id is not None:
                return self._DEFAULTS[attr_id]
        return value

    def _virtual_id(self, key: Any) -> int | None:
        try:
            attr_id = self.find_attribute(key).id
        except KeyError:
            return None
        return attr_id if attr_id in VIRTUAL_IDS else None

    @property
    def temperature(self) -> int | None:
        return temperature_whole_degrees(
            super().get(TemperatureMeasurement.AttributeDefs.measured_value.id)
        )

    def _update_attribute(self, attrid: Any, value: Any) -> None:
        if (
            attrid == TemperatureMeasurement.AttributeDefs.measured_value.id
            and value == INVALID_TEMPERATURE
        ):
            value = None
        super()._update_attribute(attrid, value)
        if attrid in (
            TemperatureMeasurement.AttributeDefs.measured_value.id,
            DRY_COOKING_TEMP_ID,
        ):
            self._evaluate()
        elif attrid == DRY_COOKING_TIME_ID and self._dry_start is not None:
            self._schedule_dry_check()

    # --- Tørrkoking (Homey: handleCurrentTemperature) -----------------------------

    def _evaluate(self) -> None:
        temp = self.temperature
        threshold = self.get(DRY_COOKING_TEMP_ID)
        if temp is None or temp < threshold:
            self._clear_dry_cooking()
            return
        if self._dry_start is None:
            _LOGGER.debug("[%s] tørrkoke-tidtaker startet", self.endpoint.device.ieee)
            self._dry_start = time.monotonic()
            self._schedule_poll(FAST_POLL_INTERVAL)
            self._schedule_dry_check()
        else:
            self._check_dry_cooking()

    def _remaining(self) -> float:
        assert self._dry_start is not None
        limit = self.get(DRY_COOKING_TIME_ID) * 60
        return limit - (time.monotonic() - self._dry_start)

    def _check_dry_cooking(self) -> None:
        self._dry_handle = None
        if self._dry_start is None or self.get(DRY_COOKING_ID):
            return
        if self._remaining() <= 0:
            _LOGGER.warning("[%s] Tørrkoking detektert", self.endpoint.device.ieee)
            super()._update_attribute(DRY_COOKING_ID, t.Bool.true)
        else:
            self._schedule_dry_check()

    def _schedule_dry_check(self) -> None:
        if self._dry_handle is not None:
            self._dry_handle.cancel()
            self._dry_handle = None
        loop = _running_loop()
        if loop is None or self._dry_start is None:
            return
        self._dry_handle = loop.call_later(
            max(self._remaining(), 0.0), self._check_dry_cooking
        )

    def _clear_dry_cooking(self) -> None:
        if self._dry_handle is not None:
            self._dry_handle.cancel()
            self._dry_handle = None
        was_running = self._dry_start is not None
        self._dry_start = None
        if self.get(DRY_COOKING_ID):
            super()._update_attribute(DRY_COOKING_ID, t.Bool.false)
        if was_running:
            self._schedule_poll(POLL_INTERVAL)

    # --- Polling ------------------------------------------------------------------

    def _schedule_poll(self, delay: float) -> None:
        if self._poll_handle is not None:
            self._poll_handle.cancel()
            self._poll_handle = None
        loop = _running_loop()
        if loop is None:
            return
        self._poll_handle = loop.call_later(delay, self._poll)

    def _poll(self) -> None:
        self._poll_handle = None
        device = self.endpoint.device
        if device.application.devices.get(device.ieee) is not device:
            return  # enheten er fjernet
        self.create_catching_task(self._read_temperature())
        self._schedule_poll(
            FAST_POLL_INTERVAL if self._dry_start is not None else POLL_INTERVAL
        )

    async def _read_temperature(self) -> None:
        await super().read_attributes(
            [TemperatureMeasurement.AttributeDefs.measured_value.name], allow_cache=False
        )

    # --- Les/skriv ----------------------------------------------------------------

    async def read_attributes(
        self,
        attributes: list[int | str],
        allow_cache: bool = False,
        only_cache: bool = False,
        manufacturer: int | t.uint16_t | None = UNDEFINED,
    ) -> Any:
        """Virtuelle attributter finnes bare lokalt."""
        success: dict[int | str, Any] = {}
        failure: dict[int | str, Any] = {}
        remaining: list[int | str] = []
        for attr in attributes:
            if self._virtual_id(attr) is not None:
                success[attr] = self.get(attr)
            else:
                remaining.append(attr)
        if remaining:
            ok, failed = await super().read_attributes(
                remaining, allow_cache, only_cache, manufacturer
            )
            success.update(ok)
            failure.update(failed)
        return success, failure

    async def write_attributes(
        self, attributes: dict[str | int, Any], manufacturer: int | None = UNDEFINED, **kwargs
    ) -> list:
        records: list[foundation.WriteAttributesStatusRecord] = []
        remaining: dict[str | int, Any] = {}
        for key, value in attributes.items():
            attr_id = self._virtual_id(key)
            if attr_id is None:
                remaining[key] = value
            elif attr_id == DRY_COOKING_ID:
                records.append(
                    foundation.WriteAttributesStatusRecord(
                        foundation.Status.READ_ONLY, attr_id
                    )
                )
            else:
                bounds = (
                    DRY_COOKING_TEMP_RANGE
                    if attr_id == DRY_COOKING_TEMP_ID
                    else DRY_COOKING_TIME_RANGE
                )
                self._update_attribute(attr_id, t.uint8_t(_clamp(value, bounds)))
        if remaining:
            result = await super().write_attributes(remaining, manufacturer, **kwargs)
            records.extend(result[0])
        failed = [r for r in records if r.status != foundation.Status.SUCCESS]
        return [failed or [foundation.WriteAttributesStatusRecord(foundation.Status.SUCCESS)]]


def _running_loop() -> asyncio.AbstractEventLoop | None:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _builder() -> QuirkBuilder:
    builder = QuirkBuilder(STOVE_GUARD_MANUFACTURERS[0], STOVE_GUARD_MODELS[0])
    for manufacturer in STOVE_GUARD_MANUFACTURERS:
        for model in STOVE_GUARD_MODELS:
            if (manufacturer, model) != (STOVE_GUARD_MANUFACTURERS[0], STOVE_GUARD_MODELS[0]):
                builder = builder.applies_to(manufacturer, model)
    return builder


_TEMP_ID = TemperatureMeasurement.cluster_id
A = StoveGuardTemperature.AttributeDefs

namron_stove_guard = (
    _builder()
    .friendly_name(manufacturer="Namron", model="Komfyrvakt 1402790")
    .replaces(StoveGuardOnOff)
    .replaces(StoveGuardElectricalMeasurement)
    .replaces(StoveGuardTemperature)
    # Short override (endepunkt 2): ikke i Homey, betydning ukjent.
    .prevent_default_entity_creation(endpoint_id=2, cluster_id=OnOff.cluster_id)
    .binary_sensor(
        A.dry_cooking.name,
        _TEMP_ID,
        device_class=BinarySensorDeviceClass.HEAT,
        entity_type=EntityType.STANDARD,
        translation_key="dry_cooking",
        fallback_name="Tørrkoking",
    )
    .number(
        A.dry_cooking_temp_threshold.name,
        _TEMP_ID,
        min_value=DRY_COOKING_TEMP_RANGE[0],
        max_value=DRY_COOKING_TEMP_RANGE[1],
        step=1,
        unit=UnitOfTemperature.CELSIUS,
        translation_key="dry_cooking_temp_threshold",
        fallback_name="Tørrkoking temperaturterskel",
    )
    .number(
        A.dry_cooking_time_threshold.name,
        _TEMP_ID,
        min_value=DRY_COOKING_TIME_RANGE[0],
        max_value=DRY_COOKING_TIME_RANGE[1],
        step=1,
        unit="min",
        translation_key="dry_cooking_time_threshold",
        fallback_name="Tørrkoking tidsgrense",
    )
)
namron_stove_guard.add_to_registry()
