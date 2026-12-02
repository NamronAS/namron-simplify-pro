"""Energihistorikk for Innsikt-fanen i appen (`GET /systems/{id}/insights/energy`).

Kilden er HA sin recorder-statistikk (`recorder/statistics_during_period`), ikke rå
tilstandshistorikk: statistikken er allerede nedsamplet (5 min korttid, time langtid) og er
det HA selv bruker i energidashbordet. Per enhet velges én kilde:

1. En kWh-måler (`sensor` med device_class `energy`, state_class `total`/`total_increasing`)
   gir `change` per periode - det enheten faktisk har målt.
2. Ellers en effektsensor (device_class `power`, state_class `measurement`) - `mean` (W) per
   periode ganget med periodens lengde. Grovere, men bedre enn ingenting.

Enheter uten noen av delene tas ikke med. Vi estimerer ikke forbruk ut fra merkeeffekt slik
mockupen gjør - det ville vist tall som ser målt ut uten å være det.

Responsen har samme form som mockupens `getEnergyHistory` (namron-simplify-frontend,
`lib/core/mock/mock_energy.dart`): én felles `samples`-liste (start + `minutes`) og kWh per
enhet justert mot den. Appen summerer samplene til timer/dager/måneder selv. Oppløsningen:

- periode over `DAILY_THRESHOLD` (årsvisning): døgnstatistikk
- ellers timestatistikk, pluss 5-minutters statistikk for timen som pågår (langtidsstatistikk
  for en time skrives først når timen er ferdig, så «I dag» ville ellers mangle siste stolpe)

HA sine entity-ID-er forlater aldri gatewayen - responsen har bare app-enhets-ID-er.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, Awaitable, Callable

DAILY_THRESHOLD = timedelta(days=40)
MAX_RANGE = timedelta(days=800)

_ENERGY_STATE_CLASSES = {"total", "total_increasing"}

StatisticsFetcher = Callable[..., Awaitable[dict[str, list[dict[str, Any]]]]]


def pick_energy_source(device: dict[str, Any]) -> tuple[str, str] | None:
    """`(statistic_id, kind)` for enheten, der kind er `energy` (kWh-måler) eller `power`.

    Deaktiverte entiteter har ingen tilstand og dermed ingen `device_class` i attributtene,
    så de faller ut av seg selv.
    """
    energy: list[str] = []
    power: list[str] = []
    for entity in device.get("entities") or []:
        entity_id = str(entity.get("entity_id") or "")
        if not entity_id.startswith("sensor.") or entity.get("disabled_by"):
            continue
        attrs = entity.get("attributes") if isinstance(entity.get("attributes"), dict) else {}
        device_class = attrs.get("device_class")
        state_class = attrs.get("state_class")
        if device_class == "energy" and state_class in _ENERGY_STATE_CLASSES:
            energy.append(entity_id)
        elif device_class == "power" and state_class == "measurement":
            power.append(entity_id)
    if energy:
        return sorted(energy)[0], "energy"
    if power:
        return sorted(power)[0], "power"
    return None


def _as_utc(value: datetime) -> datetime:
    """Naive tider tolkes som UTC (appen sender alltid med tidssone)."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _parse_stat_time(value: Any) -> datetime | None:
    """HA sender `start`/`end` som millisekunder siden epoch (nyere versjoner) eller ISO."""
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    if isinstance(value, str):
        try:
            return _as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        except ValueError:
            return None
    return None


def _floor_hour(value: datetime) -> datetime:
    return value.replace(minute=0, second=0, microsecond=0)


def _sample_kwh(row: dict[str, Any], kind: str, minutes: float) -> float | None:
    if kind == "energy":
        change = row.get("change")
        # En måler som nullstilles (bytte/fabrikkreset) kan gi negativ change - ikke vis det
        # som negativt forbruk.
        return max(float(change), 0.0) if isinstance(change, (int, float)) else None
    mean = row.get("mean")
    if not isinstance(mean, (int, float)):
        return None
    return max(float(mean), 0.0) * minutes / 60 / 1000


def build_energy_history(
    devices: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    stats: list[dict[str, list[dict[str, Any]]]],
) -> dict[str, Any]:
    """Slår sammen statistikk-svarene til appens form. Ren funksjon, testes direkte.

    `stats` er ett eller flere svar fra `recorder/statistics_during_period` (f.eks. time +
    5 min); samplene fra alle svarene legges i én felles, sortert tidslinje.
    """
    room_names = {area.get("area_id"): area.get("name") for area in areas or []}
    sources: list[tuple[dict[str, Any], str, str]] = []
    for device in devices or []:
        source = pick_energy_source(device)
        if source:
            sources.append((device, *source))

    # (start, minutes) -> kWh per statistic_id
    grid: dict[tuple[datetime, int], dict[str, float]] = {}
    for response in stats:
        for statistic_id, rows in (response or {}).items():
            kind = next((k for _, sid, k in sources if sid == statistic_id), None)
            if kind is None:
                continue
            for row in rows or []:
                start = _parse_stat_time(row.get("start"))
                end = _parse_stat_time(row.get("end"))
                if start is None or end is None or end <= start:
                    continue
                minutes = round((end - start).total_seconds() / 60)
                kwh = _sample_kwh(row, kind, minutes)
                if kwh is None:
                    continue
                bucket = grid.setdefault((start, minutes), {})
                bucket[statistic_id] = bucket.get(statistic_id, 0.0) + kwh

    keys = sorted(grid)
    out_devices: list[dict[str, Any]] = []
    for device, statistic_id, _kind in sources:
        area_id = device.get("area_id")
        out_devices.append(
            {
                "id": device.get("id"),
                "name": device.get("name_by_user") or device.get("name") or "",
                "class": device.get("class") or "other",
                "model": device.get("model"),
                "room_id": area_id,
                "room_name": room_names.get(area_id),
                "kwh": [round(grid[key].get(statistic_id, 0.0), 4) for key in keys],
            }
        )

    return {
        "samples": [
            {"start": start.isoformat().replace("+00:00", "Z"), "minutes": minutes}
            for start, minutes in keys
        ],
        "devices": out_devices,
    }


async def get_energy_history(
    devices: list[dict[str, Any]],
    areas: list[dict[str, Any]],
    fetch_statistics: StatisticsFetcher,
    from_at: datetime,
    to_at: datetime,
    now: datetime,
) -> dict[str, Any]:
    """Henter statistikk for [from_at, to_at) (avkortet ved `now`) og bygger svaret.

    `fetch_statistics` er `ha_client.statistics_during_period`, injisert for testbarhet.
    """
    start = _as_utc(from_at)
    now = _as_utc(now)
    end = min(_as_utc(to_at), now)

    sources = [s for s in (pick_energy_source(d) for d in devices or []) if s]
    statistic_ids = sorted({sid for sid, _ in sources})
    if not statistic_ids or end <= start:
        return build_energy_history(devices, areas, [])

    common = {
        "statistic_ids": statistic_ids,
        "types": ["change", "mean"],
        "units": {"energy": "kWh", "power": "W"},
    }
    responses: list[dict[str, list[dict[str, Any]]]] = []
    if end - start > DAILY_THRESHOLD:
        responses.append(await fetch_statistics(start_time=start, end_time=end, period="day", **common))
    else:
        current_hour = _floor_hour(now)
        hourly_end = min(end, current_hour)
        if hourly_end > start:
            responses.append(
                await fetch_statistics(start_time=start, end_time=hourly_end, period="hour", **common)
            )
        if end > current_hour:
            responses.append(
                await fetch_statistics(
                    start_time=max(start, current_hour), end_time=end, period="5minute", **common
                )
            )
    return build_energy_history(devices, areas, responses)
