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

# Forklaringstekst for innstillinger der tittelen ikke er nok, nøkkel = setting-id (quirkens
# `translation_key`). HA-entiteter har ikke noe beskrivelsesfelt, så teksten kan ikke komme fra
# quirken - den ligger her ved siden av. Appen viser et info-ikon når `hint` er satt.
# Norsk, som titlene (samme lokaliseringsbegrensning).
_HINTS: dict[str, str] = {
    # Namron vribryter 4512798 (0xE004/0x0006)
    "namron_level_color_mode": (
        "Manuelt: bryteren blir værende i siste modus.\n"
        "Automatisk: bryteren går automatisk tilbake til lysstyrkekontroll etter 10 sekunder."
    ),
}


# Batteribrytere som sover: skriving legges i kø i quirken og sendes når enheten våkner.
# Appen viser teksten etter en innstillingsendring, så brukeren vet at endringen ikke er
# på enheten ennå og hvordan den vekkes. Nøkkel = HA-modell (quirkens friendly_name).
_WAKE_HINT_NAMRON = (
    "Bryteren sover for å spare batteri. Endringen er lagret og sendes til bryteren "
    "neste gang den våkner.\nTrippeltrykk på knappen for å vekke den nå."
)
_WAKE_HINTS: dict[str, str] = {
    "Simplify vribryter": _WAKE_HINT_NAMRON,  # 4512798 / 4512797_98
    "Simplify trådløs bryter": _WAKE_HINT_NAMRON,  # 4512793 / 4512794
}


# Reserverte setting-id-er (translation_key) for synkstatus fra quirks med skrivekø, se
# zha_quirks/quirks/namron_rotary_4512798.py. Vises ikke som egne rader: `pending_settings`
# blir `pending: true` på hver innstilling som venter, `sync_error` blir enhetens `sync_error`.
_PENDING_SETTINGS_ID = "pending_settings"
_SYNC_ERROR_ID = "sync_error"
_SYNC_STATUS_IDS = {_PENDING_SETTINGS_ID, _SYNC_ERROR_ID}
# Bindingsstatus fra bryternes bindingskø (namron_binding.py) - vises i bryterbildet via
# `.../bindings`, aldri som innstillinger. Se switch_bindings.py.
_BINDING_STATUS_IDS = {"bindings", "binding_error"}
# Diagnostikk-sensorer som appen får som capability i stedet (se capabilities.py,
# `_SENSOR_TRANSLATION_KEY_MAP`) - en rå ISO-tid hører ikke hjemme i innstillingslisten.
_CAPABILITY_STATUS_IDS = {"last_motion"}
_NO_SYNC_VALUE = {"", "ingen", "unknown", "unavailable", None}


def _sync_value(entities: list[dict[str, Any]], setting_id: str) -> str | None:
    for found_id, entity in _setting_entities(entities, include_sync_status=True):
        if found_id == setting_id:
            state = entity.get("state")
            return None if state in _NO_SYNC_VALUE else str(state)
    return None


def pending_setting_ids(entities: list[dict[str, Any]]) -> set[str]:
    """Setting-id-er som er lagt i kø, men ikke levert til (sovende) enhet ennå."""
    raw = _sync_value(entities, _PENDING_SETTINGS_ID)
    return {part.strip() for part in raw.split(",") if part.strip()} if raw else set()


def sync_error_for(entities: list[dict[str, Any]]) -> str | None:
    """Siste feil fra skrivekøen (enheten avviste en verdi), eller None."""
    return _sync_value(entities, _SYNC_ERROR_ID)


def wake_hint_for(model: str | None) -> str | None:
    """Forklaring på hvordan en sovende enhet vekkes, eller None."""
    return _WAKE_HINTS.get(model or "")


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


def _setting_entities(
    entities: list[dict[str, Any]], *, include_sync_status: bool = False
) -> list[tuple[str, dict[str, Any]]]:
    """(setting_id, entity) for hver entitet som skal vises som innstilling, med unike id-er.

    Synkstatus-sensorene (`pending_settings`/`sync_error`) er ikke innstillinger og tas bare
    med når `include_sync_status` er satt."""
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
        if base in _SYNC_STATUS_IDS and not include_sync_status:
            continue
        if base in _BINDING_STATUS_IDS or base in _CAPABILITY_STATUS_IDS:
            continue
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
        "hint": _HINTS.get(setting_id),
        "pending": False,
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
    pending = pending_setting_ids(entities)
    for setting in settings:
        setting["pending"] = setting["id"] in pending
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
