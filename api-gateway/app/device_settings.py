"""Enhetsinnstillinger: HA sine config-/diagnostic-entiteter som én generisk liste for appen.

Capabilities (`capabilities.py`) beskriver hva enheten *gjør* (av/på, settpunkt, effekt).
Innstillinger beskriver hvordan den er *konfigurert* (hysterese, skjermelementer, gulvføler)
og hva den rapporterer om seg selv (feil, firmware-versjon, signalstyrke). HA skiller de to
med `entity_category`: `config` = innstilling, `diagnostic` = driftsinfo. Det er det samme
skillet ZHA-quirkene våre setter med `EntityType.CONFIG`/`DIAGNOSTIC`.

Modellen er bevisst generisk: appen tegner en innstilling ut fra `type`/`ui_component`, ikke ut
fra hvilken enhet den tilhører. En ny quirk med nye innstillinger dukker dermed opp i appen uten
app-endring - titler og grenser kommer fra quirken (`fallback_name`, min/maks/steg).

`id` er stabil og HA-uavhengig av entity_id (arkitekturprinsipp 2): quirkens
`translation_key` når den finnes, ellers en slug av HA sitt navn på entiteten.
"""
from __future__ import annotations

import re
from typing import Any

from app.capabilities import CapabilityError, is_identify_button

_CATEGORIES = ("config", "diagnostic")

# Domener vi vet hvordan vi viser/skriver. `update` (firmware) hører til OTA-flyten, ikke her.
_SETTING_DOMAINS = {"switch", "number", "select", "button", "sensor", "binary_sensor"}

_UNAVAILABLE = {"unavailable", "unknown", None}

class SettingError(CapabilityError):
    """Kastes når en innstillingsskriving ikke kan oversettes til en HA-kommando."""


def _domain(entity: dict[str, Any]) -> str:
    return str(entity.get("entity_id") or "").split(".", 1)[0]


def _attrs(entity: dict[str, Any]) -> dict[str, Any]:
    attrs = entity.get("attributes")
    return attrs if isinstance(attrs, dict) else {}


def _slug(text: str) -> str:
    text = text.lower().translate(str.maketrans({"æ": "ae", "ø": "o", "å": "a"}))
    return re.sub(r"[^a-z0-9]+", "_", text).strip("_") or "setting"


def _title(entity: dict[str, Any]) -> str:
    return str(entity.get("name") or entity.get("original_name") or entity.get("translation_key") or _domain(entity))


def _to_number(value: Any) -> float | int | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return int(number) if number.is_integer() else number


def _setting_entities(entities: list[dict[str, Any]]) -> list[tuple[str, dict[str, Any]]]:
    """(setting_id, entity) for hver entitet som skal vises som innstilling, med unike id-er."""
    result: list[tuple[str, dict[str, Any]]] = []
    used: set[str] = set()
    for entity in entities:
        if entity.get("entity_category") not in _CATEGORIES:
            continue
        if _domain(entity) not in _SETTING_DOMAINS:
            continue
        # Deaktiverte/skjulte entiteter har ingen state i HA - og er bevisst skjult.
        if entity.get("disabled_by") or entity.get("hidden_by"):
            continue
        # Identifiser har egen knapp i appen (via `button`-capabilityen).
        if is_identify_button(entity):
            continue
        base = str(entity.get("translation_key") or _slug(_title(entity)))
        setting_id, n = base, 2
        while setting_id in used:
            setting_id, n = f"{base}_{n}", n + 1
        used.add(setting_id)
        result.append((setting_id, entity))
    return result


def _build_setting(setting_id: str, entity: dict[str, Any]) -> dict[str, Any]:
    domain = _domain(entity)
    attrs = _attrs(entity)
    state = entity.get("state")
    category = entity.get("entity_category")
    available = state != "unavailable"
    writable = category == "config" and domain in {"switch", "number", "select", "button"}

    setting: dict[str, Any] = {
        "id": setting_id,
        "title": _title(entity),
        "category": category,
        "available": available,
        "setable": writable,
        "unit": attrs.get("unit_of_measurement"),
    }

    if domain in {"switch", "binary_sensor"}:
        setting.update(
            type="boolean",
            value=None if state in _UNAVAILABLE else state == "on",
            ui_component="toggle" if writable else "sensor",
        )
    elif domain == "number":
        value = _to_number(state)
        lo, hi = _to_number(attrs.get("min")), _to_number(attrs.get("max"))
        # En verdi utenfor enhetens eget område er ikke en innstilt verdi, men en markør -
        # f.eks. Namron-termostatens maks gulvtemperatur = 0 når gulvbeskyttelse er av.
        if value is not None and ((lo is not None and value < lo) or (hi is not None and value > hi)):
            value = None
        setting.update(
            type="number",
            value=value,
            min=lo,
            max=hi,
            step=_to_number(attrs.get("step")),
            ui_component="stepper",
        )
    elif domain == "select":
        options = [str(option) for option in attrs.get("options") or []]
        setting.update(
            type="enum",
            value=None if state in _UNAVAILABLE else state,
            options=[{"id": option, "title": option} for option in options],
            ui_component="picker",
        )
    elif domain == "button":
        setting.update(type="action", value=None, ui_component="button")
    else:  # sensor
        number = _to_number(state)
        setting.update(
            type="number" if number is not None else "string",
            value=number if number is not None else (None if state in _UNAVAILABLE else state),
            ui_component="sensor",
        )
    return setting


def build_settings(entities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Innstillinger (`config`) først, så diagnostikk - alfabetisk på tittel innen hver gruppe,
    slik at f.eks. alle «Skjerm aktiv: …» havner ved siden av hverandre."""
    settings = [_build_setting(setting_id, entity) for setting_id, entity in _setting_entities(entities)]
    settings.sort(key=lambda s: (_CATEGORIES.index(s["category"]), s["title"].casefold()))
    return settings


def resolve_setting_command(entities: list[dict[str, Any]], setting_id: str, value: Any) -> dict[str, Any]:
    """Oversetter `PUT .../settings/{settingId}` til ett HA-servicekall.

    Kaster `KeyError` hvis innstillingen ikke finnes, `SettingError` hvis verdien er ugyldig
    eller innstillingen ikke kan skrives.
    """
    entity = dict(_setting_entities(entities)).get(setting_id)
    if entity is None:
        raise KeyError(setting_id)
    setting = _build_setting(setting_id, entity)
    if not setting["setable"]:
        raise SettingError(f"Innstillingen '{setting_id}' kan ikke endres")
    if not setting["available"]:
        raise SettingError(f"Innstillingen '{setting_id}' er utilgjengelig (enheten svarer ikke)")

    entity_id = entity["entity_id"]
    domain = _domain(entity)

    if domain == "switch":
        if not isinstance(value, bool):
            raise SettingError("Verdien må være true eller false")
        return {"domain": "switch", "service": "turn_on" if value else "turn_off", "service_data": {"entity_id": entity_id}}

    if domain == "number":
        if isinstance(value, bool) or _to_number(value) is None:
            raise SettingError("Verdien må være et tall")
        number = float(value)
        lo, hi = setting.get("min"), setting.get("max")
        if (lo is not None and number < lo) or (hi is not None and number > hi):
            raise SettingError(f"Verdien må være mellom {lo} og {hi}")
        return {"domain": "number", "service": "set_value", "service_data": {"entity_id": entity_id, "value": number}}

    if domain == "select":
        option_ids = [option["id"] for option in setting["options"]]
        if str(value) not in option_ids:
            raise SettingError(f"Ugyldig valg. Gyldige valg: {', '.join(option_ids)}")
        return {"domain": "select", "service": "select_option", "service_data": {"entity_id": entity_id, "option": str(value)}}

    if domain == "button":
        return {"domain": "button", "service": "press", "service_data": {"entity_id": entity_id}}

    raise SettingError(f"Innstillingen '{setting_id}' kan ikke endres")
