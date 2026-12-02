"""Innsikt: energihistorikk fra HA sin recorder-statistikk (energy_history.py + ruten)."""
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import HTTPException

import app.main as main
from app.energy_history import build_energy_history, get_energy_history, pick_energy_source
from app.state_store import GatewayStateStore

H = 3600 * 1000


def _ms(dt: datetime) -> float:
    return dt.timestamp() * 1000


def _sensor(entity_id, device_class, state_class, **extra):
    return {"entity_id": entity_id, "attributes": {"device_class": device_class, "state_class": state_class}, **extra}


DIMMER = {
    "id": "dev-dimmer",
    "name": "Puck dimmer",
    "name_by_user": "Stuelys",
    "class": "light",
    "model": "4512788",
    "area_id": "stue",
    "entities": [
        {"entity_id": "light.puck", "attributes": {}},
        _sensor("sensor.puck_power", "power", "measurement"),
        _sensor("sensor.puck_summation_delivered", "energy", "total_increasing"),
    ],
}
THERMOSTAT = {
    "id": "dev-thermo",
    "name": "Termostat bad",
    "class": "thermostat",
    "model": "4512795",
    "area_id": "bad",
    "entities": [_sensor("sensor.thermo_power", "power", "measurement")],
}
SWITCH = {"id": "dev-switch", "name": "Bryter", "class": "remote", "entities": [_sensor("sensor.b_battery", "battery", "measurement")]}
AREAS = [{"area_id": "stue", "name": "Stue"}, {"area_id": "bad", "name": "Bad"}]


class PickSourceTests(unittest.TestCase):
    def test_meter_beats_power(self):
        self.assertEqual(pick_energy_source(DIMMER), ("sensor.puck_summation_delivered", "energy"))

    def test_power_fallback(self):
        self.assertEqual(pick_energy_source(THERMOSTAT), ("sensor.thermo_power", "power"))

    def test_unmetered_device_has_no_source(self):
        self.assertIsNone(pick_energy_source(SWITCH))

    def test_disabled_entity_is_skipped(self):
        device = {"entities": [_sensor("sensor.x", "energy", "total_increasing", disabled_by="user")]}
        self.assertIsNone(pick_energy_source(device))


class BuildTests(unittest.TestCase):
    def test_merges_meter_and_power_into_one_timeline(self):
        t0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
        stats = [
            {
                "sensor.puck_summation_delivered": [
                    {"start": _ms(t0), "end": _ms(t0) + H, "change": 0.12},
                    {"start": _ms(t0) + H, "end": _ms(t0) + 2 * H, "change": -5.0},  # målerreset
                ],
                "sensor.thermo_power": [{"start": _ms(t0) + H, "end": _ms(t0) + 2 * H, "mean": 1500.0}],
                "sensor.ukjent": [{"start": _ms(t0), "end": _ms(t0) + H, "change": 9.0}],
            }
        ]
        out = build_energy_history([DIMMER, THERMOSTAT, SWITCH], AREAS, stats)

        self.assertEqual(out["samples"], [
            {"start": "2026-12-01T10:00:00Z", "minutes": 60},
            {"start": "2026-12-01T11:00:00Z", "minutes": 60},
        ])
        by_id = {d["id"]: d for d in out["devices"]}
        self.assertEqual(set(by_id), {"dev-dimmer", "dev-thermo"})
        self.assertEqual(by_id["dev-dimmer"]["kwh"], [0.12, 0.0])
        self.assertEqual(by_id["dev-thermo"]["kwh"], [0.0, 1.5])
        self.assertEqual(by_id["dev-dimmer"]["name"], "Stuelys")
        self.assertEqual(by_id["dev-dimmer"]["room_name"], "Stue")
        self.assertEqual(by_id["dev-thermo"]["class"], "thermostat")
        # HA-entity-ID-er skal aldri ut til appen.
        self.assertNotIn("sensor.", str(out))


class FetchTests(unittest.IsolatedAsyncioTestCase):
    async def test_today_uses_hourly_plus_5min_for_current_hour(self):
        now = datetime(2026, 12, 2, 14, 25, tzinfo=UTC)
        t = now.replace(minute=0)
        fetch = AsyncMock(side_effect=[
            {"sensor.puck_summation_delivered": [{"start": _ms(t - timedelta(hours=1)), "end": _ms(t), "change": 0.5}]},
            {"sensor.puck_summation_delivered": [
                {"start": _ms(t), "end": _ms(t) + 5 * 60000, "change": 0.01},
                {"start": _ms(t) + 5 * 60000, "end": _ms(t) + 10 * 60000, "change": 0.02},
            ]},
        ])
        out = await get_energy_history([DIMMER], AREAS, fetch, datetime(2026, 12, 2, tzinfo=UTC), now, now)

        periods = [call.kwargs["period"] for call in fetch.await_args_list]
        self.assertEqual(periods, ["hour", "5minute"])
        self.assertEqual(fetch.await_args_list[0].kwargs["end_time"], t)
        self.assertEqual(fetch.await_args_list[1].kwargs["start_time"], t)
        self.assertEqual([s["minutes"] for s in out["samples"]], [60, 5, 5])
        self.assertEqual(out["devices"][0]["kwh"], [0.5, 0.01, 0.02])

    async def test_year_uses_daily_statistics(self):
        now = datetime(2026, 12, 2, 14, tzinfo=UTC)
        fetch = AsyncMock(return_value={})
        await get_energy_history([DIMMER], AREAS, fetch, datetime(2026, 1, 1, tzinfo=UTC), now, now)
        self.assertEqual([c.kwargs["period"] for c in fetch.await_args_list], ["day"])

    async def test_no_metered_devices_skips_ha(self):
        fetch = AsyncMock()
        now = datetime(2026, 12, 2, tzinfo=UTC)
        out = await get_energy_history([SWITCH], AREAS, fetch, now - timedelta(days=1), now, now)
        fetch.assert_not_awaited()
        self.assertEqual(out, {"samples": [], "devices": []})

    async def test_future_end_is_capped_at_now(self):
        now = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
        fetch = AsyncMock(return_value={})
        await get_energy_history([DIMMER], AREAS, fetch, now - timedelta(hours=3), now + timedelta(days=1), now)
        self.assertEqual([c.kwargs["period"] for c in fetch.await_args_list], ["hour"])
        self.assertEqual(fetch.await_args_list[0].kwargs["end_time"], now)


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig = (main.ha.get_devices, main.ha.get_areas, main.ha.statistics_during_period, main.state_store)
        self._tmp = tempfile.TemporaryDirectory()
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp.name) / "gateway.db"))
        main.ha.get_devices = AsyncMock(return_value=[DIMMER])
        main.ha.get_areas = AsyncMock(return_value=AREAS)

    async def asyncTearDown(self):
        main.ha.get_devices, main.ha.get_areas, main.ha.statistics_during_period, main.state_store = self._orig
        self._tmp.cleanup()

    async def test_rejects_inverted_range(self):
        t = datetime(2026, 12, 2, tzinfo=UTC)
        with self.assertRaises(HTTPException) as ctx:
            await main.get_energy_history("system-primary", "admin", from_at=t, to_at=t - timedelta(hours=1))
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_ha_failure_is_502(self):
        main.ha.statistics_during_period = AsyncMock(side_effect=RuntimeError("nede"))
        t = datetime.now(UTC)
        with self.assertRaises(HTTPException) as ctx:
            await main.get_energy_history("system-primary", "admin", from_at=t - timedelta(hours=3), to_at=t)
        self.assertEqual(ctx.exception.status_code, 502)

    async def test_response_model_serializes_class(self):
        out = main.EnergyHistory.model_validate(
            build_energy_history([DIMMER], AREAS, [])
        ).model_dump(by_alias=True)
        self.assertEqual(out["devices"][0]["class"], "light")


if __name__ == "__main__":
    unittest.main()
