"""
Capability-basert enhetsmodell - Homey-inspirert lag over HA sine rå entiteter.

Se `docs/api/capability-model-proposal.md` i app-repoet (`namron-simplify-pro-app`) for
bakgrunn og fullt skjema. Kort fortalt: i stedet for at appen må kjenne HA sitt
domene/service-vokabular (`light.turn_on` + `brightness_pct`, `climate.set_temperature` +
`temperature`, ...), eksponerer vi en flat, normalisert `capabilities`/`capabilities_obj`
per enhet, og tar imot skriving via én uniform vei (`resolve_capability_command`) som
oversetter tilbake til riktig HA-service internt.

Dette er lagt til additivt ved siden av eksisterende `build_device_payloads`-felt
(`state`, `brightness`, `hvac_mode`, ...) - ingen eksisterende felt fjernes her.
"""
from __future__ import annotations

import colorsys
from datetime import UTC, datetime
from typing import Any


class CapabilityError(ValueError):
    """Kastes når en capability-skriving ikke kan oversettes til en HA-kommando."""


# ---------------------------------------------------------------------------
# class-vokabular: styrer design (flis/detaljside) i appen, ikke innhold
# ---------------------------------------------------------------------------

_DEVICE_TYPE_TO_CLASS = {
    "light": "light",
    "switch": "socket",
    "climate": "thermostat",
    "cover": "windowcoverings",
    "sensor": "sensor",
    "binary_sensor": "alarm_sensor",
    "lock": "lock",
    "fan": "fan",
    "remote": "remote",
}


def infer_device_class(device_type: str) -> str:
    """Mapper dagens `_infer_device_type`-resultat (HA-domene-nært) til vår `class`-enum."""
    return _DEVICE_TYPE_TO_CLASS.get(device_type, "other")


# ---------------------------------------------------------------------------
# Capability-metadata: norske titler + skjema-hint delt mellom alle enheter
# ---------------------------------------------------------------------------

_TITLES: dict[str, str] = {
    "onoff": "På/av",
    "dim": "Lysstyrke",
    "light_hue": "Fargetone",
    "light_saturation": "Fargemetning",
    "light_temperature": "Fargetemperatur",
    "light_mode": "Fargemodus",
    "target_temperature": "Måltemperatur",
    "regulator_level": "Effektnivå",
    "thermostat_preset": "Arbeidsmodus",
    "measure_temperature": "Måletemperatur",
    "thermostat_mode": "Driftsmodus",
    "thermostat_action": "Status",
    "measure_humidity": "Luftfuktighet",
    "measure_power": "Effekt",
    "meter_power": "Forbruk",
    "measure_voltage": "Spenning",
    "measure_current": "Strøm",
    "measure_battery": "Batterinivå",
    "measure_pressure": "Lufttrykk",
    "measure_luminance": "Lysstyrke (lux)",
    "measure_co2": "CO2-nivå",
    "measure_pm25": "Svevestøv (PM2.5)",
    "meter_water": "Vannforbruk",
    "meter_gas": "Gassforbruk",
    "windowcoverings_state": "Bevegelse",
    "windowcoverings_set": "Posisjon",
    "windowcoverings_tilt_set": "Lamellvinkel",
    "locked": "Låst",
    "fan_speed": "Viftehastighet",
    "alarm_contact": "Dør/vindu",
    "alarm_motion": "Bevegelse",
    "alarm_water": "Vannlekkasje",
    "alarm_smoke": "Røyk",
    "alarm_co": "CO-varsel",
    "alarm_heat": "Overtemperatur",
    "alarm_tamper": "Sabotasje",
    "alarm_battery": "Lavt batteri",
    "alarm_generic": "Varsel",
    "last_motion": "Siste bevegelse",
    "button": "Trykk",
}


def _cap(
    capability_id: str,
    value: Any,
    *,
    type_: str,
    getable: bool = True,
    setable: bool = False,
    unit: str | None = None,
    min_: float | None = None,
    max_: float | None = None,
    step: float | None = None,
    decimals: int | None = None,
    ui_component: str = "sensor",
    options: list[dict[str, str]] | None = None,
    instance: str | None = None,
) -> dict[str, Any]:
    obj: dict[str, Any] = {
        "id": capability_id,
        "value": value,
        "type": type_,
        "getable": getable,
        "setable": setable,
        "title": _TITLES.get(capability_id, capability_id),
        "unit": unit,
        "ui_component": ui_component,
    }
    if min_ is not None:
        obj["min"] = min_
    if max_ is not None:
        obj["max"] = max_
    if step is not None:
        obj["step"] = step
    if decimals is not None:
        obj["decimals"] = decimals
    if options is not None:
        obj["options"] = options
    if instance is not None:
        obj["instance"] = instance
    return obj


def _to_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


# ---------------------------------------------------------------------------
# Sensor device_class -> capability-id (kun lesbare måleverdier/varsler)
# ---------------------------------------------------------------------------

_SENSOR_DEVICE_CLASS_MAP: dict[str, tuple[str, str | None]] = {
    "power": ("measure_power", "W"),
    "energy": ("meter_power", "kWh"),
    "temperature": ("measure_temperature", "°C"),
    "humidity": ("measure_humidity", "%"),
    "battery": ("measure_battery", "%"),
    "voltage": ("measure_voltage", "V"),
    "current": ("measure_current", "A"),
    "pressure": ("measure_pressure", "hPa"),
    "atmospheric_pressure": ("measure_pressure", "hPa"),
    "illuminance": ("measure_luminance", "lux"),
    "carbon_dioxide": ("measure_co2", "ppm"),
    "pm25": ("measure_pm25", "µg/m³"),
    "water": ("meter_water", "m³"),
    "gas": ("meter_gas", "m³"),
}

_BINARY_SENSOR_DEVICE_CLASS_MAP: dict[str, str] = {
    "motion": "alarm_motion",
    "occupancy": "alarm_motion",
    "door": "alarm_contact",
    "window": "alarm_contact",
    "opening": "alarm_contact",
    "garage_door": "alarm_contact",
    "smoke": "alarm_smoke",
    "gas": "alarm_co",
    "carbon_monoxide": "alarm_co",
    "moisture": "alarm_water",
    "heat": "alarm_heat",
    "tamper": "alarm_tamper",
    "battery": "alarm_battery",
}

_HVAC_MODE_TO_THERMOSTAT_MODE = {
    "off": "off",
    "heat": "heat",
    "cool": "cool",
    "auto": "auto",
    "heat_cool": "auto",
    "fan_only": "fan",
}
_THERMOSTAT_MODE_TO_HVAC_MODE = {v: k for k, v in reversed(_HVAC_MODE_TO_THERMOSTAT_MODE.items())}
_THERMOSTAT_MODE_TO_HVAC_MODE.setdefault("fan", "fan_only")

# HA sin `hvac_action` (hva termostaten faktisk gjør nå - fra reléstatus, ikke et gjett ut fra
# rom- og måltemperatur) -> lesbar `thermostat_action`. Ukjente HA-verdier (drying, fan,
# preheating, defrosting) havner i `idle`.
_HVAC_ACTION_TO_THERMOSTAT_ACTION = {
    "heating": "heating",
    "cooling": "cooling",
    "idle": "idle",
    "off": "off",
}
_THERMOSTAT_ACTION_TITLES = {
    "heating": "Varmer",
    "cooling": "Kjøler",
    "idle": "Hviler",
    "off": "Av",
}

_THERMOSTAT_MODE_TITLES = {
    "off": "Av",
    "heat": "Varme",
    "cool": "Kjøling",
    "auto": "Auto",
    "fan": "Vifte",
}


def _light_color_temp_kelvin(attrs: dict[str, Any]) -> float | None:
    kelvin = _to_float(attrs.get("color_temp_kelvin"))
    if kelvin is not None:
        return kelvin
    mireds = _to_float(attrs.get("color_temp"))
    if mireds and mireds > 0:
        return round(1_000_000 / mireds)
    return None


def _light_hue_saturation(attrs: dict[str, Any]) -> tuple[float, float] | None:
    """Henter hue (0..1) / saturation (0..1) fra hvilken som helst farge-representasjon HA rapporterer."""
    hs = attrs.get("hs_color")
    if isinstance(hs, (list, tuple)) and len(hs) == 2:
        hue, sat = hs
        return _clamp(float(hue) / 360.0, 0.0, 1.0), _clamp(float(sat) / 100.0, 0.0, 1.0)

    for key in ("rgb_color", "rgbw_color", "rgbww_color"):
        rgb = attrs.get(key)
        if isinstance(rgb, (list, tuple)) and len(rgb) >= 3:
            r, g, b = (int(v) / 255.0 for v in rgb[:3])
            hue, sat, _v = colorsys.rgb_to_hsv(r, g, b)
            return hue, sat
    return None


def _build_light_capabilities(attrs: dict[str, Any], state: str | None) -> dict[str, dict[str, Any]]:
    caps: dict[str, dict[str, Any]] = {}
    caps["onoff"] = _cap("onoff", state == "on", type_="boolean", setable=True, ui_component="toggle")

    supported_modes = set(attrs.get("supported_color_modes") or [])
    has_color = bool(supported_modes & {"hs", "rgb", "rgbw", "rgbww", "xy"}) or _light_hue_saturation(attrs) is not None
    has_color_temp = "color_temp" in supported_modes or attrs.get("color_temp_kelvin") is not None or attrs.get("color_temp") is not None

    if "brightness" in attrs or "brightness" in supported_modes or supported_modes:
        brightness = _to_float(attrs.get("brightness"))
        value = round(_clamp(brightness, 0, 255) / 255, 2) if brightness is not None else None
        caps["dim"] = _cap(
            "dim", value, type_="number", setable=True, min_=0, max_=1, step=0.01,
            decimals=2, ui_component="slider",
        )

    if has_color_temp:
        kelvin = _light_color_temp_kelvin(attrs)
        caps["light_temperature"] = _cap(
            "light_temperature", kelvin, type_="number", setable=True, unit="K",
            min_=2000, max_=6500, step=100, ui_component="slider",
        )

    if has_color:
        hs = _light_hue_saturation(attrs)
        hue, sat = hs if hs is not None else (None, None)
        caps["light_hue"] = _cap(
            "light_hue", hue, type_="number", setable=True, min_=0, max_=1, step=0.01,
            decimals=2, ui_component="color",
        )
        caps["light_saturation"] = _cap(
            "light_saturation", sat, type_="number", setable=True, min_=0, max_=1, step=0.01,
            decimals=2, ui_component="color",
        )

    if has_color and has_color_temp:
        color_mode = attrs.get("color_mode")
        mode_value = "temperature" if color_mode == "color_temp" else "color" if color_mode else None
        # v1: kun lesbar. HA har ingen egen "bytt modus"-kommando - modus følger av hvilket
        # felt (hs_color/rgb.../color_temp) som sist ble satt, se resolve_capability_command.
        caps["light_mode"] = _cap(
            "light_mode", mode_value, type_="enum", setable=False, ui_component="picker",
            options=[{"id": "color", "title": "Farge"}, {"id": "temperature", "title": "Fargetemperatur"}],
        )

    return caps


def _build_climate_capabilities(attrs: dict[str, Any], state: str | None) -> dict[str, dict[str, Any]]:
    caps: dict[str, dict[str, Any]] = {}
    target = _to_float(attrs.get("temperature"))
    caps["target_temperature"] = _cap(
        "target_temperature", target, type_="number", setable=True, unit="°C",
        min_=_to_float(attrs.get("min_temp")) or 5, max_=_to_float(attrs.get("max_temp")) or 35,
        step=_to_float(attrs.get("target_temp_step")) or 0.5, decimals=1, ui_component="slider",
    )

    current = _to_float(attrs.get("current_temperature"))
    if current is not None:
        caps["measure_temperature"] = _cap(
            "measure_temperature", current, type_="number", unit="°C", decimals=1,
        )

    hvac_modes = attrs.get("hvac_modes") or ([state] if state else [])
    options = []
    for mode in hvac_modes:
        mode_id = _HVAC_MODE_TO_THERMOSTAT_MODE.get(mode, mode)
        options.append({"id": mode_id, "title": _THERMOSTAT_MODE_TITLES.get(mode_id, mode_id)})
    caps["thermostat_mode"] = _cap(
        "thermostat_mode", _HVAC_MODE_TO_THERMOSTAT_MODE.get(state or "", state), type_="enum",
        setable=True, ui_component="picker", options=options or None,
    )

    # Bare når integrasjonen rapporterer den - appen faller ellers tilbake på eget estimat.
    hvac_action = attrs.get("hvac_action")
    if hvac_action is not None:
        caps["thermostat_action"] = _cap(
            "thermostat_action", _HVAC_ACTION_TO_THERMOSTAT_ACTION.get(str(hvac_action), "idle"),
            type_="enum", options=[{"id": k, "title": v} for k, v in _THERMOSTAT_ACTION_TITLES.items()],
        )

    humidity = _to_float(attrs.get("current_humidity"))
    if humidity is not None:
        caps["measure_humidity"] = _cap("measure_humidity", humidity, type_="number", unit="%")

    return caps


def _build_cover_capabilities(attrs: dict[str, Any], state: str | None) -> dict[str, dict[str, Any]]:
    caps: dict[str, dict[str, Any]] = {}
    direction = {"opening": "up", "closing": "down"}.get(state or "", "idle")
    caps["windowcoverings_state"] = _cap(
        "windowcoverings_state", direction, type_="enum", setable=True, ui_component="picker",
        options=[{"id": "up", "title": "Opp"}, {"id": "idle", "title": "Stopp"}, {"id": "down", "title": "Ned"}],
    )
    position = _to_float(attrs.get("current_position"))
    if position is not None:
        caps["windowcoverings_set"] = _cap(
            "windowcoverings_set", round(_clamp(position, 0, 100) / 100, 2), type_="number",
            setable=True, min_=0, max_=1, step=0.01, decimals=2, ui_component="slider",
        )
    tilt = _to_float(attrs.get("current_tilt_position"))
    if tilt is not None:
        caps["windowcoverings_tilt_set"] = _cap(
            "windowcoverings_tilt_set", round(_clamp(tilt, 0, 100) / 100, 2), type_="number",
            setable=True, min_=0, max_=1, step=0.01, decimals=2, ui_component="slider",
        )
    return caps


def _build_fan_capabilities(attrs: dict[str, Any], state: str | None) -> dict[str, dict[str, Any]]:
    caps: dict[str, dict[str, Any]] = {}
    caps["onoff"] = _cap("onoff", state == "on", type_="boolean", setable=True, ui_component="toggle")
    percentage = _to_float(attrs.get("percentage"))
    if percentage is not None:
        caps["fan_speed"] = _cap(
            "fan_speed", round(_clamp(percentage, 0, 100) / 100, 2), type_="number",
            setable=True, min_=0, max_=1, step=0.01, decimals=2, ui_component="slider",
        )
    return caps


# Namron-termostaten (4512795/4512796) kan stå i «Effektregulator»-modus: fast pådrag i % av
# en periode, uten føler. Da betyr settpunktet ingenting, og appen skal vise en %-velger i
# stedet. Modusen og nivået er config-entiteter fra ZHA-quirken (translation_key under).
_CONTROL_MODE_KEY = "namron_control_mode"
_CONTROL_MODE_REGULATOR = "Effektregulator"
_REGULATOR_LEVEL_KEY = "regulator_percentage"


def _find_by_translation_key(entities: list[dict[str, Any]], key: str) -> dict[str, Any] | None:
    return next((entity for entity in entities if entity.get("translation_key") == key), None)


# Arbeidsmodus (Manuell/Hjem/Borte/Natt/Ferie) - en vanlig `select` på termostaten (ikke
# config), som quirken eksponerer med translation_key `work_mode`. Appen viser den som et
# raskt modusvalg på flisa.
_PRESET_KEY = "work_mode"


def _preset_entity(entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    entity = _find_by_translation_key(entities, _PRESET_KEY)
    if entity is None or entity.get("disabled_by") or not str(entity.get("entity_id", "")).startswith("select."):
        return None
    return entity


def _build_preset_capability(entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    entity = _preset_entity(entities)
    if entity is None:
        return None
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    options = [str(option) for option in attrs.get("options") or []]
    state = entity.get("state")
    return _cap(
        "thermostat_preset", None if state in {"unavailable", "unknown", None} else state,
        type_="enum", setable=state != "unavailable" and bool(options), ui_component="picker",
        options=[{"id": option, "title": option} for option in options],
    )


def is_regulator_mode(entities: list[dict[str, Any]]) -> bool:
    mode = _find_by_translation_key(entities, _CONTROL_MODE_KEY)
    return mode is not None and mode.get("state") == _CONTROL_MODE_REGULATOR


def _regulator_level_entity(entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Nivå-entiteten, men bare hvis den er aktiv i HA (deaktiverte entiteter har ingen state
    og kan ikke skrives via `number.set_value`)."""
    entity = _find_by_translation_key(entities, _REGULATOR_LEVEL_KEY)
    if entity is None or entity.get("disabled_by"):
        return None
    return entity


def _build_regulator_capability(entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not is_regulator_mode(entities):
        return None
    entity = _regulator_level_entity(entities) or {}
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    lo = _to_float(attrs.get("min")) or 10
    hi = _to_float(attrs.get("max")) or 100
    value = _to_float(entity.get("state"))
    # Enheten rapporterer 0 før nivået er satt (utenfor 10-100) - ikke en reell verdi.
    if value is not None and not lo <= value <= hi:
        value = None
    # Bare et `number` kan skrives. Namron 4512758/59 (T7E) har nivået som sensor (PI Heating
    # Demand) - enheten ignorerer skriving, så appen viser det uten skyveknapp.
    writable = str(entity.get("entity_id", "")).startswith("number.")
    return _cap(
        "regulator_level", value, type_="number",
        setable=writable and entity.get("state") != "unavailable", unit="%",
        min_=lo, max_=hi, step=_to_float(attrs.get("step")) or 10, decimals=0,
        ui_component="slider",
    )


def primary_entities(entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entitetene som representerer selve enheten - dvs. uten HA `entity_category`.

    HA merker innstillinger (`config`) og driftsinfo (`diagnostic`) med `entity_category`.
    Disse beskriver ikke hva enheten *er*: Namron-termostaten (4512795/4512796) har f.eks.
    et dusin `switch.*`-entiteter for skjermelementer, frostvakt, ukeprogram osv. Tas de med,
    blir termostaten klassifisert som bryter, og `onoff` kan treffe en innstillingsbryter.
    Faller tilbake til alle entiteter hvis enheten bare har kategoriserte entiteter.
    """
    primary = [entity for entity in entities if not entity.get("entity_category")]
    return primary or list(entities)


def is_identify_button(entity: dict[str, Any]) -> bool:
    """HA sin «Identifiser»-knapp (blinker/piper enheten). ZHA merker den `diagnostic`, så den
    faller utenfor `primary_entities` - men appen bruker den via `button`-capabilityen."""
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    return str(entity.get("entity_id") or "").startswith("button.") and attrs.get("device_class") == "identify"


def _find_identify_button(entities: list[dict[str, Any]]) -> dict[str, Any] | None:
    return next((entity for entity in entities if is_identify_button(entity)), None)


def build_capabilities(entities: list[dict[str, Any]]) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Bygger `capabilities`/`capabilities_obj` for en enhet ut fra dens grupperte HA-entiteter.

    Flere entiteter kan bidra til samme capabilities_obj (f.eks. en dimmer sin `light.*` gir
    onoff/dim, mens en tilhørende `sensor.*` med device_class=power gir measure_power) -
    akkurat slik en Homey-enhet kan ha capabilities fra flere underliggende clusters.
    """
    capabilities_obj: dict[str, dict[str, Any]] = {}

    for entity in primary_entities(entities):
        entity_id = str(entity.get("entity_id") or "")
        domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        state = entity.get("state")

        if domain == "light":
            capabilities_obj.update(_build_light_capabilities(attrs, state))
        elif domain == "switch":
            capabilities_obj.setdefault(
                "onoff", _cap("onoff", state == "on", type_="boolean", setable=True, ui_component="toggle")
            )
        elif domain == "climate":
            capabilities_obj.update(_build_climate_capabilities(attrs, state))
        elif domain == "cover":
            capabilities_obj.update(_build_cover_capabilities(attrs, state))
        elif domain == "fan":
            capabilities_obj.update(_build_fan_capabilities(attrs, state))
        elif domain == "lock":
            capabilities_obj["locked"] = _cap(
                "locked", state == "locked", type_="boolean", setable=True, ui_component="toggle"
            )
        elif domain == "sensor":
            device_class = attrs.get("device_class") or entity.get("device_class")
            mapped = _SENSOR_DEVICE_CLASS_MAP.get(device_class or "")
            if mapped:
                capability_id, unit = mapped
                value = _to_float(state)
                capabilities_obj[capability_id] = _cap(capability_id, value, type_="number", unit=unit)
        elif domain == "binary_sensor":
            device_class = attrs.get("device_class") or entity.get("device_class")
            capability_id = _BINARY_SENSOR_DEVICE_CLASS_MAP.get(device_class or "", "alarm_generic")
            capabilities_obj[capability_id] = _cap(capability_id, state == "on", type_="boolean")
        elif domain == "button":
            capabilities_obj["button"] = _cap("button", None, type_="boolean", getable=False, setable=True, ui_component="button")

    if "button" not in capabilities_obj and _find_identify_button(entities) is not None:
        capabilities_obj["button"] = _cap("button", None, type_="boolean", getable=False, setable=True, ui_component="button")

    # Batteri og sabotasje merker ZHA som `diagnostic`, så de faller utenfor `primary_entities`
    # - men for en batteridrevet sensor er de en del av hva appen skal vise og automatisere på.
    for entity in entities:
        if not entity.get("entity_category"):
            continue
        capability_id = _capability_for_entity(entity)
        if capability_id not in _STATUS_CAPABILITIES or capability_id in capabilities_obj:
            continue
        state = entity.get("state")
        if capability_id == "measure_battery":
            capabilities_obj[capability_id] = _cap(capability_id, _to_float(state), type_="number", unit="%")
        elif capability_id == "last_motion":
            # ISO 8601 i UTC (eller null før første deteksjon). Appen viser relativ tid
            # («for 12 s siden») og oppdaterer den selv - verdien endres bare ved ny deteksjon.
            capabilities_obj[capability_id] = _cap(capability_id, _to_iso_timestamp(state), type_="timestamp")
        else:
            capabilities_obj[capability_id] = _cap(capability_id, state == "on", type_="boolean")

    # Finnes bare når termostaten står i effektregulator-modus - tilstedeværelsen er selve
    # signalet til appen om å vise %-velger i stedet for temperaturvelger.
    if "target_temperature" in capabilities_obj:
        regulator = _build_regulator_capability(entities)
        if regulator is not None:
            capabilities_obj["regulator_level"] = regulator
        preset = _build_preset_capability(entities)
        if preset is not None:
            capabilities_obj["thermostat_preset"] = preset

    return sorted(capabilities_obj.keys()), capabilities_obj


# ---------------------------------------------------------------------------
# Skriving: capability-id + verdi -> HA domain/service/service_data
# ---------------------------------------------------------------------------

def _find_entity(entities: list[dict[str, Any]], domain: str) -> dict[str, Any] | None:
    for entity in entities:
        entity_id = str(entity.get("entity_id") or "")
        if entity_id.split(".", 1)[0] == domain:
            return entity
    return None


# Statusverdier som ZHA merker `diagnostic`, men som appen likevel skal vise/automatisere på.
_STATUS_CAPABILITIES = frozenset({"measure_battery", "alarm_tamper", "alarm_battery", "last_motion"})

# Quirk-sensorer (translation_key) som gir en egen capability uavhengig av device_class.
_SENSOR_TRANSLATION_KEY_MAP: dict[str, str] = {
    "last_motion": "last_motion",  # zha_quirks/quirks/namron_sensors_4512762.py
}


def _to_iso_timestamp(state: Any) -> str | None:
    """HA sin tidsstempel-state -> ISO 8601 i UTC, ellers None (unknown/unavailable/tom)."""
    if not isinstance(state, str) or not state:
        return None
    try:
        parsed = datetime.fromisoformat(state)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).isoformat()


def _capability_for_entity(entity: dict[str, Any]) -> str | None:
    """Capability-id en sensor/binary_sensor-entitet gir, ut fra `device_class`."""
    entity_id = str(entity.get("entity_id") or "")
    domain = entity_id.split(".", 1)[0] if "." in entity_id else ""
    attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
    device_class = attrs.get("device_class") or entity.get("device_class")
    if domain == "sensor" and entity.get("translation_key") in _SENSOR_TRANSLATION_KEY_MAP:
        return _SENSOR_TRANSLATION_KEY_MAP[entity["translation_key"]]
    if domain == "sensor":
        mapped = _SENSOR_DEVICE_CLASS_MAP.get(device_class or "")
        return mapped[0] if mapped else None
    if domain == "binary_sensor":
        return _BINARY_SENSOR_DEVICE_CLASS_MAP.get(device_class or "", "alarm_generic")
    return None


def _find_capability_entity(
    entities: list[dict[str, Any]], all_entities: list[dict[str, Any]], domain: str, capability_id: str
) -> dict[str, Any] | None:
    """Entiteten som faktisk gir `capability_id` - ikke bare første entitet i domenet.

    En temp/fukt-sensor har to `sensor.*`, en dørsensor har kontakt + sabotasje som
    `binary_sensor.*`. Statusverdier (batteri/sabotasje) letes etter også blant
    diagnostikk-entitetene. Faller tilbake til første entitet i domenet uten `device_class`
    (eldre/ukjente enheter), aldri til en entitet som beviselig gir noe annet.
    """
    pool = all_entities if capability_id in _STATUS_CAPABILITIES else entities
    candidates = [e for e in pool if str(e.get("entity_id") or "").split(".", 1)[0] == domain]
    for entity in candidates:
        if _capability_for_entity(entity) == capability_id:
            return entity
    for entity in candidates:
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        if not (attrs.get("device_class") or entity.get("device_class")):
            return entity
    return None


def resolve_capability_command(
    entities: list[dict[str, Any]], capability_id: str, value: Any
) -> dict[str, Any]:
    """Oversetter en `PUT .../capabilities/{capabilityId}`-skriving til én HA-servicekall.

    Kaster `CapabilityError` hvis capability-en ikke finnes på enheten eller ikke er skrivbar.
    """
    all_entities = entities
    entities = primary_entities(entities)
    if capability_id in {"onoff"}:
        entity = _find_entity(entities, "light") or _find_entity(entities, "switch") or _find_entity(entities, "fan")
        if entity is None:
            raise CapabilityError("Fant ingen styrbar entitet for onoff")
        entity_id = entity["entity_id"]
        domain = entity_id.split(".", 1)[0]
        return {"domain": domain, "service": "turn_on" if value else "turn_off", "service_data": {"entity_id": entity_id}}

    if capability_id == "dim":
        entity = _find_entity(entities, "light")
        if entity is None:
            raise CapabilityError("Fant ingen light-entitet for dim")
        brightness = round(_clamp(float(value), 0, 1) * 255)
        return {
            "domain": "light", "service": "turn_on",
            "service_data": {"entity_id": entity["entity_id"], "brightness": brightness},
        }

    if capability_id == "light_temperature":
        entity = _find_entity(entities, "light")
        if entity is None:
            raise CapabilityError("Fant ingen light-entitet for light_temperature")
        kelvin = round(_clamp(float(value), 2000, 6500))
        return {
            "domain": "light", "service": "turn_on",
            "service_data": {"entity_id": entity["entity_id"], "color_temp_kelvin": kelvin},
        }

    if capability_id in {"light_hue", "light_saturation"}:
        entity = _find_entity(entities, "light")
        if entity is None:
            raise CapabilityError(f"Fant ingen light-entitet for {capability_id}")
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        current = _light_hue_saturation(attrs) or (0.0, 1.0)
        hue, sat = current
        if capability_id == "light_hue":
            hue = _clamp(float(value), 0, 1)
        else:
            sat = _clamp(float(value), 0, 1)
        return {
            "domain": "light", "service": "turn_on",
            "service_data": {"entity_id": entity["entity_id"], "hs_color": [round(hue * 360, 1), round(sat * 100, 1)]},
        }

    if capability_id == "target_temperature":
        entity = _find_entity(entities, "climate")
        if entity is None:
            raise CapabilityError("Fant ingen climate-entitet for target_temperature")
        return {
            "domain": "climate", "service": "set_temperature",
            "service_data": {"entity_id": entity["entity_id"], "temperature": float(value)},
        }

    if capability_id == "thermostat_preset":
        capability = _build_preset_capability(all_entities)
        entity = _preset_entity(all_entities)
        if capability is None or entity is None:
            raise CapabilityError("Enheten har ingen arbeidsmodus")
        option_ids = [option["id"] for option in capability.get("options") or []]
        if str(value) not in option_ids:
            raise CapabilityError(f"Ugyldig arbeidsmodus. Gyldige valg: {', '.join(option_ids)}")
        return {
            "domain": "select", "service": "select_option",
            "service_data": {"entity_id": entity["entity_id"], "option": str(value)},
        }

    if capability_id == "regulator_level":
        capability = _build_regulator_capability(all_entities)
        if capability is None:
            raise CapabilityError("Termostaten står ikke i effektregulator-modus")
        entity = _regulator_level_entity(all_entities)
        if entity is None or not capability["setable"]:
            raise CapabilityError(
                "Effektnivå-entiteten er deaktivert eller utilgjengelig i Home Assistant"
            )
        lo, hi, step = capability["min"], capability["max"], capability["step"]
        level = _clamp(float(value), lo, hi)
        level = _clamp(lo + round((level - lo) / step) * step, lo, hi)
        return {
            "domain": "number", "service": "set_value",
            "service_data": {"entity_id": entity["entity_id"], "value": level},
        }

    if capability_id == "thermostat_mode":
        entity = _find_entity(entities, "climate")
        if entity is None:
            raise CapabilityError("Fant ingen climate-entitet for thermostat_mode")
        hvac_mode = _THERMOSTAT_MODE_TO_HVAC_MODE.get(str(value), str(value))
        return {
            "domain": "climate", "service": "set_hvac_mode",
            "service_data": {"entity_id": entity["entity_id"], "hvac_mode": hvac_mode},
        }

    if capability_id == "windowcoverings_state":
        entity = _find_entity(entities, "cover")
        if entity is None:
            raise CapabilityError("Fant ingen cover-entitet for windowcoverings_state")
        service = {"up": "open_cover", "down": "close_cover", "idle": "stop_cover"}.get(str(value))
        if service is None:
            raise CapabilityError("windowcoverings_state må være 'up', 'down' eller 'idle'")
        return {"domain": "cover", "service": service, "service_data": {"entity_id": entity["entity_id"]}}

    if capability_id == "windowcoverings_set":
        entity = _find_entity(entities, "cover")
        if entity is None:
            raise CapabilityError("Fant ingen cover-entitet for windowcoverings_set")
        position = round(_clamp(float(value), 0, 1) * 100)
        return {
            "domain": "cover", "service": "set_cover_position",
            "service_data": {"entity_id": entity["entity_id"], "position": position},
        }

    if capability_id == "windowcoverings_tilt_set":
        entity = _find_entity(entities, "cover")
        if entity is None:
            raise CapabilityError("Fant ingen cover-entitet for windowcoverings_tilt_set")
        tilt = round(_clamp(float(value), 0, 1) * 100)
        return {
            "domain": "cover", "service": "set_cover_tilt_position",
            "service_data": {"entity_id": entity["entity_id"], "tilt_position": tilt},
        }

    if capability_id == "locked":
        entity = _find_entity(entities, "lock")
        if entity is None:
            raise CapabilityError("Fant ingen lock-entitet for locked")
        return {
            "domain": "lock", "service": "lock" if value else "unlock",
            "service_data": {"entity_id": entity["entity_id"]},
        }

    if capability_id == "fan_speed":
        entity = _find_entity(entities, "fan")
        if entity is None:
            raise CapabilityError("Fant ingen fan-entitet for fan_speed")
        percentage = round(_clamp(float(value), 0, 1) * 100)
        return {
            "domain": "fan", "service": "set_percentage",
            "service_data": {"entity_id": entity["entity_id"], "percentage": percentage},
        }

    if capability_id == "button":
        entity = _find_entity(entities, "button") or _find_identify_button(all_entities)
        if entity is None:
            raise CapabilityError("Fant ingen button-entitet")
        return {"domain": "button", "service": "press", "service_data": {"entity_id": entity["entity_id"]}}

    raise CapabilityError(f"Capability '{capability_id}' er ikke skrivbar")


# ---------------------------------------------------------------------------
# Lesing for automasjoner: capability-id -> hvilken entitet + Jinja-uttrykk som
# leser den normaliserte verdien. Leseside-speilbilde av `resolve_capability_command`
# over - se docs/api/automation-model.md ("Generisk, capability-drevet UI") i app-repoet
# for hvorfor automasjons-laget må gå via denne funksjonen i stedet for å hardkode en
# egen enhetstype-liste.
# ---------------------------------------------------------------------------

class CapabilityWatch:
    """Alt automation_compiler.py trenger for å bygge en trigger/condition-løvnode for én
    capability på én enhet.

    - `entity_id`: hvilken HA-entitet sin tilgjengelighet skal sjekkes (for "ukjent"-status i
      Kleene-logikken, se automation_compiler.py) - IKKE nødvendigvis samme entitet
      `value_template` leser fra kan variere, men er det i praksis for alle capabilities under.
    - `kind`: "boolean" | "number" | "enum" - styrer hvilke comparatorer som gir mening.
    - `value_template`: et Jinja-uttrykk (uten `{{ }}`) som gir den normaliserte verdien -
      antar at entiteten finnes og ikke er unavailable/unknown (den sjekken gjøres av kalleren,
      se automation_compiler.py sin Kleene-innpakning).
    - `attribute`: HA-attributten verdien ligger i (f.eks. `brightness` på et lys), eller `None`
      når verdien er selve tilstanden. Brukes av "changed"-triggeren så den bare slår til når
      akkurat denne verdien endres, og forteller at en tallterskel må lese `value_template`
      i stedet for tilstanden.
    - `unknown_template`: valgfritt Jinja-uttrykk som er sant når verdien ikke finnes akkurat
      nå (f.eks. fargetemperatur på et slukket lys) - løvnoden blir da 'unknown' i Kleene-
      logikken i stedet for å sammenligne mot en falsk 0.
    """

    __slots__ = ("entity_id", "kind", "value_template", "attribute", "unknown_template")

    def __init__(
        self,
        entity_id: str,
        kind: str,
        value_template: str,
        attribute: str | None = None,
        unknown_template: str | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.kind = kind
        self.value_template = value_template
        self.attribute = attribute
        self.unknown_template = unknown_template


# capability-id -> (HA-domene å lete etter, kind, value_template-factory(entity_id))
_DIRECT_SENSOR_CAPABILITIES = {
    "measure_power", "meter_power", "measure_voltage", "measure_current", "measure_battery",
    "measure_pressure", "measure_luminance", "measure_co2", "measure_pm25", "meter_water",
    "meter_gas", "measure_humidity",
}
_DIRECT_ALARM_CAPABILITIES = {
    "alarm_contact", "alarm_motion", "alarm_water", "alarm_smoke", "alarm_co", "alarm_heat",
    "alarm_tamper", "alarm_battery", "alarm_generic",
}


def resolve_capability_watch(entities: list[dict[str, Any]], capability_id: str) -> CapabilityWatch:
    """Finner hvilken entitet + Jinja-uttrykk en trigger/condition på `capability_id` skal lese.

    Kaster `CapabilityError` hvis capability-en ikke finnes på enheten eller ikke (ennå) er
    støttet som automasjons-mål - se "IKKE STØTTET ENNÅ" på enkelte capabilities under; disse
    krever skalering (0..1-normalisering) i selve Jinja-uttrykket og er bevisst utelatt til de
    faktisk trengs, fremfor å risikere en subtilt feil terskelverdi i en automasjon.
    """
    all_entities = entities
    entities = primary_entities(entities)
    if capability_id == "onoff":
        entity = _find_entity(entities, "light") or _find_entity(entities, "switch") or _find_entity(entities, "fan")
        if entity is None:
            raise CapabilityError("Fant ingen styrbar entitet for onoff")
        entity_id = entity["entity_id"]
        return CapabilityWatch(entity_id, "boolean", f"states('{entity_id}') == 'on'")

    if capability_id == "locked":
        entity = _find_entity(entities, "lock")
        if entity is None:
            raise CapabilityError("Fant ingen lock-entitet for locked")
        entity_id = entity["entity_id"]
        return CapabilityWatch(entity_id, "boolean", f"states('{entity_id}') == 'locked'")

    if capability_id == "button":
        entity = _find_entity(entities, "button") or _find_identify_button(all_entities)
        if entity is None:
            raise CapabilityError("Fant ingen button-entitet")
        # Ingen meningsfull verdi å lese - kun "changed" (selve trykket) gir mening, se
        # automation_compiler.py sin `changed`-comparator som ikke bruker value_template.
        return CapabilityWatch(entity["entity_id"], "boolean", "true")

    if capability_id in _DIRECT_ALARM_CAPABILITIES:
        entity = _find_capability_entity(entities, all_entities, "binary_sensor", capability_id)
        if entity is None:
            raise CapabilityError(f"Fant ingen binary_sensor-entitet for {capability_id}")
        entity_id = entity["entity_id"]
        return CapabilityWatch(entity_id, "boolean", f"states('{entity_id}') == 'on'")

    if capability_id in _DIRECT_SENSOR_CAPABILITIES:
        entity = _find_capability_entity(entities, all_entities, "sensor", capability_id)
        if entity is None:
            raise CapabilityError(f"Fant ingen sensor-entitet for {capability_id}")
        entity_id = entity["entity_id"]
        return CapabilityWatch(entity_id, "number", f"states('{entity_id}') | float(0)")

    if capability_id == "target_temperature":
        entity = _find_entity(entities, "climate")
        if entity is None:
            raise CapabilityError("Fant ingen climate-entitet for target_temperature")
        entity_id = entity["entity_id"]
        return CapabilityWatch(
            entity_id, "number", f"state_attr('{entity_id}', 'temperature') | float(0)", attribute="temperature"
        )

    if capability_id == "dim":
        # Samme skala som capabilities_obj (0..1 = brightness/255). Et slukket lys har ingen
        # `brightness`-attributt og regnes som 0 - "lysstyrke under 10 %" er da sant, som
        # brukeren forventer.
        entity = _find_entity(entities, "light")
        if entity is None:
            raise CapabilityError("Fant ingen light-entitet for dim")
        entity_id = entity["entity_id"]
        return CapabilityWatch(
            entity_id, "number",
            f"(((state_attr('{entity_id}', 'brightness') | float(0)) / 255) | round(2))",
            attribute="brightness",
        )

    if capability_id == "light_temperature":
        # Kelvin, som i capabilities_obj. Et slukket lys har ingen fargetemperatur - da er
        # verdien ukjent (ikke 0 K, som ville gjort "under 3000 K" sant).
        entity = _find_entity(entities, "light")
        if entity is None:
            raise CapabilityError("Fant ingen light-entitet for light_temperature")
        entity_id = entity["entity_id"]
        return CapabilityWatch(
            entity_id, "number",
            f"(state_attr('{entity_id}', 'color_temp_kelvin') | float(0))",
            attribute="color_temp_kelvin",
            unknown_template=f"state_attr('{entity_id}', 'color_temp_kelvin') is none",
        )

    if capability_id == "measure_temperature":
        # Kan komme fra en ren sensor (direkte state) eller en climate-entitet sin
        # `current_temperature`-attributt - prøv temperatursensor først, samme prioritet som
        # `_find_entity` ellers ikke håndhever.
        sensor_entity = _find_capability_entity(entities, all_entities, "sensor", "measure_temperature")
        if sensor_entity is not None:
            entity_id = sensor_entity["entity_id"]
            return CapabilityWatch(entity_id, "number", f"states('{entity_id}') | float(0)")
        climate_entity = _find_entity(entities, "climate")
        if climate_entity is not None:
            entity_id = climate_entity["entity_id"]
            return CapabilityWatch(
                entity_id, "number", f"state_attr('{entity_id}', 'current_temperature') | float(0)",
                attribute="current_temperature",
            )
        raise CapabilityError("Fant ingen entitet for measure_temperature")

    if capability_id == "thermostat_mode":
        entity = _find_entity(entities, "climate")
        if entity is None:
            raise CapabilityError("Fant ingen climate-entitet for thermostat_mode")
        entity_id = entity["entity_id"]
        # HVAC-modusen ligger rått i `state` for en climate-entitet (ikke en attributt) -
        # oversett til vårt thermostat_mode-vokabular med samme mapping-tabell som lesing
        # av capabilities_obj bruker, uttrykt som en Jinja-dict siden malen kjøres i HA, ikke
        # i Python.
        mapping_pairs = ", ".join(f"'{ha}': '{app}'" for ha, app in _HVAC_MODE_TO_THERMOSTAT_MODE.items())
        return CapabilityWatch(
            entity_id, "enum",
            f"{{{mapping_pairs}}}.get(states('{entity_id}'), states('{entity_id}'))",
        )

    if capability_id == "thermostat_action":
        entity = _find_entity(entities, "climate")
        if entity is None:
            raise CapabilityError("Fant ingen climate-entitet for thermostat_action")
        entity_id = entity["entity_id"]
        mapping_pairs = ", ".join(f"'{ha}': '{app}'" for ha, app in _HVAC_ACTION_TO_THERMOSTAT_ACTION.items())
        return CapabilityWatch(
            entity_id, "enum",
            f"{{{mapping_pairs}}}.get(state_attr('{entity_id}', 'hvac_action'), 'idle')",
        )

    raise CapabilityError(
        f"Capability '{capability_id}' er ikke støttet som automasjons-mål ennå "
        "(krever skalert Jinja-uttrykk - se resolve_capability_watch)"
    )
