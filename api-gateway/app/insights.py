"""Logger for Innsikt-fanen utover strøm (`GET /systems/{id}/insights/logs`).

Én «logg» er én målbar ting på én enhet, nøkkelt på `(device_id, capability)` som i Homey
Insights: temperatur, luftfuktighet, batteri, bevegelse, vindu/dør, av/på, «varmer nå» osv.
HA-entity-ID-er brukes bare internt (`_entity_id`) og fjernes før svaret går ut.

To kilder, valgt per logg:

- **statistics** - sensorer med state_class `measurement` får langtidsstatistikk i HA
  (`recorder/statistics_during_period`): mean/min/max per time eller døgn, beholdes for alltid.
- **history** - alt annet (binærsensorer, av/på for lys og brytere, termostatens settpunkt og
  «varmer nå» som bare finnes som klima-attributter). Leses fra rå tilstandshistorikk
  (`history/history_during_period`), som HA sletter etter `recorder.purge_keep_days`. Slike
  logger har `since` = eldste kjente tilstand, så appen kan si «historikk fra ...».

Tall sendes som `samples` (`start`, `minutes`, `mean`, `min`, `max`); av/på som `intervals`
(perioder der loggen var «på»). Appen samler dem i sine egne timer/dager/måneder.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable

from app.energy_history import DAILY_THRESHOLD, _as_utc, _floor_hour, _parse_stat_time

CLIMATE = "climate"
ACTIVITY = "activity"
ALARM = "alarm"
BATTERY = "battery"

# sensor device_class -> (capability, kategori, enhet vi ber HA konvertere til)
_NUMBER_SENSORS: dict[str, tuple[str, str, str | None]] = {
    "temperature": ("measure_temperature", CLIMATE, "°C"),
    "humidity": ("measure_humidity", CLIMATE, None),
    "carbon_dioxide": ("measure_co2", CLIMATE, None),
    "pm25": ("measure_pm25", CLIMATE, None),
    "illuminance": ("measure_luminance", CLIMATE, None),
    "atmospheric_pressure": ("measure_pressure", CLIMATE, "hPa"),
    "pressure": ("measure_pressure", CLIMATE, "hPa"),
    "battery": ("measure_battery", BATTERY, None),
}
# Diagnostikk-entiteter (enhetstemperatur, LQI ...) er støy for sluttbrukeren - unntatt batteri.
_DIAGNOSTIC_ALLOWED = {"measure_battery"}

# binary_sensor device_class -> (capability, kategori)
_BINARY_SENSORS: dict[str, tuple[str, str]] = {
    "motion": ("alarm_motion", ACTIVITY),
    "occupancy": ("alarm_motion", ACTIVITY),
    "presence": ("alarm_motion", ACTIVITY),
    "door": ("alarm_contact", ACTIVITY),
    "window": ("alarm_contact", ACTIVITY),
    "opening": ("alarm_contact", ACTIVITY),
    "garage_door": ("alarm_contact", ACTIVITY),
    "smoke": ("alarm_smoke", ALARM),
    "gas": ("alarm_co", ALARM),
    "carbon_monoxide": ("alarm_co", ALARM),
    "moisture": ("alarm_water", ALARM),
    "heat": ("alarm_heat", ALARM),
    "tamper": ("alarm_tamper", ALARM),
    "problem": ("alarm_problem", ALARM),
    "battery": ("alarm_battery", BATTERY),
}

_STAT_UNITS = {"temperature": "°C", "pressure": "hPa"}
_INACTIVE_STATES = {None, "unavailable", "unknown"}

Fetcher = Callable[..., Awaitable[Any]]


# ---------------------------------------------------------------------------
# Katalog: hvilke logger finnes
# ---------------------------------------------------------------------------

def _to_float(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def build_log_catalog(devices: list[dict[str, Any]], areas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Alle logger systemet har, med nåverdi. Interne felt starter med `_`."""
    room_names = {area.get("area_id"): area.get("name") for area in areas or []}
    logs: list[dict[str, Any]] = []

    for device in devices or []:
        base = {
            "device_id": device.get("id"),
            "device_name": device.get("name_by_user") or device.get("name") or "",
            "device_class": device.get("class") or "other",
            "room_id": device.get("area_id"),
            "room_name": room_names.get(device.get("area_id")),
        }
        seen: set[str] = set()

        def add(capability: str, category: str, type_: str, unit: str | None, current: Any,
                entity_id: str, source: str, extract: str) -> None:
            log_id = f"{base['device_id']}:{capability}"
            if log_id in seen:
                return  # f.eks. to batterisensorer - første (sortert) vinner
            seen.add(log_id)
            logs.append({
                "id": log_id, **base, "capability": capability, "category": category,
                "type": type_, "unit": unit, "current": current,
                "_entity_id": entity_id, "_source": source, "_extract": extract,
            })

        entities = sorted(device.get("entities") or [], key=lambda e: str(e.get("entity_id") or ""))
        sensor_caps: set[str] = set()
        for entity in entities:
            entity_id = str(entity.get("entity_id") or "")
            if entity.get("disabled_by") or "." not in entity_id:
                continue
            domain = entity_id.split(".", 1)[0]
            attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
            state = entity.get("state")
            diagnostic = entity.get("entity_category") in ("diagnostic", "config")

            if domain == "sensor" and attrs.get("state_class") == "measurement":
                mapped = _NUMBER_SENSORS.get(attrs.get("device_class") or "")
                if not mapped or (diagnostic and mapped[0] not in _DIAGNOSTIC_ALLOWED):
                    continue
                capability, category, unit = mapped
                sensor_caps.add(capability)
                add(capability, category, "number", unit or attrs.get("unit_of_measurement"),
                    _to_float(state), entity_id, "statistics", "state")
            elif domain == "binary_sensor":
                mapped_b = _BINARY_SENSORS.get(attrs.get("device_class") or "")
                if mapped_b:
                    add(mapped_b[0], mapped_b[1], "boolean", None,
                        None if state in _INACTIVE_STATES else state == "on", entity_id, "history", "on")
            elif domain in ("light", "switch") and not diagnostic:
                add("onoff", ACTIVITY, "boolean", None,
                    None if state in _INACTIVE_STATES else state == "on", entity_id, "history", "on")

        # Termostat: settpunkt og «varmer nå» finnes bare som klima-attributter. Målt temperatur
        # kommer helst fra en egen sensor (langtidsstatistikk, se termostat-quirken); har enheten
        # ingen, brukes attributtet med den korte historikken.
        for entity in entities:
            entity_id = str(entity.get("entity_id") or "")
            if not entity_id.startswith("climate.") or entity.get("disabled_by"):
                continue
            attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
            if "measure_temperature" not in sensor_caps:
                add("measure_temperature", CLIMATE, "number", "°C", _to_float(attrs.get("current_temperature")),
                    entity_id, "history", "attr:current_temperature")
            else:
                # Sensoren har langtidsstatistikk, men bare fra den ble lagt til (quirk-oppdatering).
                # Tiden før fylles fra klima-attributtets korte historikk.
                for log in logs:
                    if log["device_id"] == base["device_id"] and log["capability"] == "measure_temperature":
                        log["_fallback_entity_id"] = entity_id
                        log["_fallback_extract"] = "attr:current_temperature"
            add("target_temperature", CLIMATE, "number", "°C", _to_float(attrs.get("temperature")),
                entity_id, "history", "attr:temperature")
            if "hvac_action" in attrs:
                add("heating", ACTIVITY, "boolean", None, attrs.get("hvac_action") == "heating",
                    entity_id, "history", "hvac_heating")
            break

    return logs


def public_log(log: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in log.items() if not k.startswith("_")}


# ---------------------------------------------------------------------------
# Statistikk (tall med langtidsstatistikk)
# ---------------------------------------------------------------------------

def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _round(value: Any) -> float | None:
    return round(float(value), 2) if isinstance(value, (int, float)) else None


def stat_samples(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[tuple[datetime, dict[str, Any]]] = []
    for row in rows or []:
        start = _parse_stat_time(row.get("start"))
        end = _parse_stat_time(row.get("end"))
        mean = _round(row.get("mean"))
        if start is None or end is None or end <= start or mean is None:
            continue
        out.append((start, {
            "start": _iso(start),
            "minutes": round((end - start).total_seconds() / 60),
            "mean": mean,
            "min": _round(row.get("min")) if row.get("min") is not None else mean,
            "max": _round(row.get("max")) if row.get("max") is not None else mean,
        }))
    return [sample for _, sample in sorted(out, key=lambda item: item[0])]


async def _fetch_statistics(fetch: Fetcher, ids: list[str], start: datetime, end: datetime,
                            now: datetime) -> dict[str, list[dict[str, Any]]]:
    if not ids or end <= start:
        return {}
    common = {"statistic_ids": ids, "types": ["mean", "min", "max"], "units": _STAT_UNITS}
    merged: dict[str, list[dict[str, Any]]] = {}

    def add(result: dict[str, Any] | None) -> None:
        for statistic_id, rows in (result or {}).items():
            merged.setdefault(statistic_id, []).extend(rows or [])

    if end - start > DAILY_THRESHOLD:
        add(await fetch(start_time=start, end_time=end, period="day", **common))
    else:
        current_hour = _floor_hour(now)
        if min(end, current_hour) > start:
            add(await fetch(start_time=start, end_time=min(end, current_hour), period="hour", **common))
        if end > current_hour:
            add(await fetch(start_time=max(start, current_hour), end_time=end, period="5minute", **common))
    return merged


# ---------------------------------------------------------------------------
# Rå historikk (av/på og klima-attributter)
# ---------------------------------------------------------------------------

def _state_time(item: dict[str, Any]) -> datetime | None:
    """HA sitt komprimerte historikkformat: `lu`/`lc` er sekunder siden epoch."""
    for key in ("lu", "lc", "last_updated", "last_changed"):
        value = item.get(key)
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, tz=UTC)
        if isinstance(value, str):
            parsed = _parse_stat_time(value)
            if parsed:
                return parsed
    return None


def _extract(item: dict[str, Any], how: str) -> Any:
    state = item.get("s", item.get("state"))
    if state in _INACTIVE_STATES:
        return None
    attrs = item.get("a", item.get("attributes")) or {}
    if how == "on":
        return state == "on"
    if how == "hvac_heating":
        return attrs.get("hvac_action") == "heating"
    if how.startswith("attr:"):
        return _to_float(attrs.get(how[5:]))
    return _to_float(state)


def _segments(items: list[dict[str, Any]], how: str, start: datetime, end: datetime):
    """(fra, til, verdi) for hver tilstand, klippet til [start, end). Verdi None = ukjent."""
    points = [(t, _extract(item, how)) for item in items or [] if (t := _state_time(item))]
    points.sort(key=lambda p: p[0])
    for i, (t, value) in enumerate(points):
        seg_start = max(t, start)
        seg_end = min(points[i + 1][0] if i + 1 < len(points) else end, end)
        if seg_end > seg_start:
            yield seg_start, seg_end, value


def history_intervals(items: list[dict[str, Any]], how: str, start: datetime, end: datetime,
                      now: datetime) -> list[dict[str, Any]]:
    """Sammenhengende perioder der loggen var «på». `end` er null hvis den fortsatt er på."""
    out: list[list[datetime]] = []
    for seg_start, seg_end, value in _segments(items, how, start, end):
        if value is not True:
            continue
        if out and out[-1][1] == seg_start:
            out[-1][1] = seg_end
        else:
            out.append([seg_start, seg_end])
    return [
        {"start": _iso(a), "end": None if b >= now else _iso(b)}
        for a, b in out
    ]


def history_samples(items: list[dict[str, Any]], how: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Tidsvektet mean/min/max per time fra en trappefunksjon av tilstander."""
    acc: dict[datetime, list[float]] = {}  # time -> [vektet sum, sekunder, min, max]
    for seg_start, seg_end, value in _segments(items, how, start, end):
        if not isinstance(value, float):
            continue
        t = seg_start
        while t < seg_end:
            hour = _floor_hour(t)
            part_end = min(seg_end, hour + timedelta(hours=1))
            secs = (part_end - t).total_seconds()
            a = acc.setdefault(hour, [0.0, 0.0, value, value])
            a[0] += value * secs
            a[1] += secs
            a[2] = min(a[2], value)
            a[3] = max(a[3], value)
            t = part_end
    return [
        {"start": _iso(hour), "minutes": 60, "mean": round(a[0] / a[1], 2), "min": round(a[2], 2), "max": round(a[3], 2)}
        for hour, a in sorted(acc.items())
        if a[1] > 0
    ]


def _since(items: list[dict[str, Any]], start: datetime) -> str | None:
    times = [t for item in items or [] if (t := _state_time(item))]
    return _iso(max(min(times), start)) if times else None


# ---------------------------------------------------------------------------
# Samlet
# ---------------------------------------------------------------------------

async def get_logs(
    devices: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    fetch_statistics: Fetcher,
    fetch_history: Fetcher,
    from_at: datetime,
    to_at: datetime,
    now: datetime,
) -> dict[str, Any]:
    """Alle logger med data for [from_at, to_at), avkortet ved `now`.

    `fetch_history` kan returnere None når HA ikke har `history`-integrasjonen lastet - da får
    historikk-loggene tomme data i stedet for at hele svaret feiler.
    """
    start = _as_utc(from_at)
    now = _as_utc(now)
    end = min(_as_utc(to_at), now)
    catalog = build_log_catalog(devices, areas)

    stat_ids = sorted({log["_entity_id"] for log in catalog if log["_source"] == "statistics"})
    hist_ids = sorted(
        {log["_entity_id"] for log in catalog if log["_source"] == "history"}
        | {log["_fallback_entity_id"] for log in catalog if log.get("_fallback_entity_id")}
    )
    stats = await _fetch_statistics(fetch_statistics, stat_ids, start, end, now)
    history: dict[str, list[dict[str, Any]]] = {}
    history_available = True
    if hist_ids and end > start:
        result = await fetch_history(start_time=start, end_time=end, entity_ids=hist_ids)
        if result is None:
            history_available = False
        else:
            history = result

    out: list[dict[str, Any]] = []
    for log in catalog:
        entity_id = log["_entity_id"]
        item = public_log(log)
        if log["_source"] == "statistics":
            samples = stat_samples(stats.get(entity_id, []))
            fallback = log.get("_fallback_entity_id")
            if fallback:
                first = samples[0]["start"] if samples else None
                older = [
                    sample
                    for sample in history_samples(history.get(fallback, []), log["_fallback_extract"], start, end)
                    if first is None or sample["start"] < first
                ]
                samples = older + samples
            item["samples"] = samples
            item["since"] = samples[0]["start"] if samples else None
        else:
            items = history.get(entity_id, [])
            item["since"] = _since(items, start)
            if log["type"] == "boolean":
                item["intervals"] = history_intervals(items, log["_extract"], start, end, now)
            else:
                item["samples"] = history_samples(items, log["_extract"], start, end)
        out.append(item)

    return {"history_available": history_available, "logs": out}
