"""Innsikt-logger utover strøm (insights.py): katalog, statistikk, rå historikk og ruten."""
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from fastapi import HTTPException

import app.main as main
from app.insights import build_log_catalog, get_logs, history_intervals, history_samples
from app.state_store import GatewayStateStore


def _e(entity_id, state=None, category=None, **attrs):
    return {"entity_id": entity_id, "state": state, "entity_category": category, "attributes": attrs}


# Som termostaten og bryteren på Pi-riggen (2026-12-02), pluss en bevegelsessensor.
THERMOSTAT = {
    "id": "dev-th", "name": "Termostat", "class": "thermostat", "area_id": "bad",
    "entities": [
        _e("climate.th", "heat", current_temperature=21.5, temperature=22.0, hvac_action="heating"),
        _e("sensor.th_fukt", "33", device_class="humidity", state_class="measurement", unit_of_measurement="%"),
        _e("sensor.th_effekt", "0", device_class="power", state_class="measurement"),
        _e("binary_sensor.th_vindu", "off", "diagnostic", device_class="window"),
        _e("binary_sensor.th_feil", "off", "diagnostic", device_class="problem"),
        _e("binary_sensor.th_frost", "off", "diagnostic", device_class="running"),
    ],
}
RELAY = {
    "id": "dev-relay", "name": "Relé", "class": "socket", "area_id": None,
    "entities": [
        _e("switch.relay", "off"),
        _e("sensor.relay_enhetstemp", "31", "diagnostic", device_class="temperature", state_class="measurement"),
    ],
}
SWITCH = {
    "id": "dev-sw", "name": "Bryter", "class": "remote",
    "entities": [_e("sensor.sw_batteri", "98", "diagnostic", device_class="battery", state_class="measurement")],
}
MOTION = {
    "id": "dev-pir", "name": "Bevegelse gang", "name_by_user": "Gang", "class": "sensor", "area_id": "gang",
    "entities": [
        _e("binary_sensor.pir", "on", device_class="motion"),
        _e("sensor.pir_temp", "19.5", device_class="temperature", state_class="measurement"),
        {**_e("sensor.pir_lux", "40", device_class="illuminance", state_class="measurement"), "disabled_by": "user"},
    ],
}
AREAS = [{"area_id": "bad", "name": "Bad"}, {"area_id": "gang", "name": "Gang"}]


def _t(h, m=0):
    return datetime(2026, 12, 2, h, m, tzinfo=UTC)


class CatalogTests(unittest.TestCase):
    def test_catalog(self):
        logs = {log["id"]: log for log in build_log_catalog([THERMOSTAT, RELAY, SWITCH, MOTION], AREAS)}
        self.assertEqual(set(logs), {
            "dev-th:measure_temperature", "dev-th:target_temperature", "dev-th:heating",
            "dev-th:measure_humidity", "dev-th:alarm_contact", "dev-th:alarm_problem",
            "dev-relay:onoff", "dev-sw:measure_battery",
            "dev-pir:alarm_motion", "dev-pir:measure_temperature",
        })
        # Termostaten uten egen temperatursensor faller tilbake på klima-attributtet.
        self.assertEqual(logs["dev-th:measure_temperature"]["_source"], "history")
        self.assertEqual(logs["dev-th:measure_temperature"]["current"], 21.5)
        self.assertEqual(logs["dev-pir:measure_temperature"]["_source"], "statistics")
        self.assertEqual(logs["dev-sw:measure_battery"]["category"], "battery")
        self.assertEqual(logs["dev-sw:measure_battery"]["current"], 98.0)
        self.assertIs(logs["dev-pir:alarm_motion"]["current"], True)
        self.assertEqual(logs["dev-pir:alarm_motion"]["device_name"], "Gang")
        self.assertEqual(logs["dev-th:heating"]["room_name"], "Bad")

    def test_thermostat_temperature_sensor_beats_attribute(self):
        th = {**THERMOSTAT, "entities": THERMOSTAT["entities"] + [
            _e("sensor.th_temp", "21.4", device_class="temperature", state_class="measurement")]}
        logs = {log["id"]: log for log in build_log_catalog([th], AREAS)}
        self.assertEqual(logs["dev-th:measure_temperature"]["_source"], "statistics")


class FallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_new_temperature_sensor_is_backfilled_from_climate_history(self):
        th = {**THERMOSTAT, "entities": THERMOSTAT["entities"] + [
            _e("sensor.th_temp", "21.4", device_class="temperature", state_class="measurement")]}
        ms = lambda dt: dt.timestamp() * 1000  # noqa: E731
        stats = AsyncMock(side_effect=[
            {"sensor.th_temp": [{"start": ms(_t(12)), "end": ms(_t(13)), "mean": 21.4, "min": 21.0, "max": 21.8}]},
            {},
        ])
        history = AsyncMock(return_value={"climate.th": [
            {"s": "heat", "a": {"current_temperature": 20.0, "hvac_action": "idle"}, "lu": _t(9).timestamp()},
        ]})
        out = await get_logs([th], AREAS, stats, history, _t(10), _t(13, 30), _t(13, 30))
        temp = next(log for log in out["logs"] if log["capability"] == "measure_temperature")
        self.assertEqual([s["start"][11:16] for s in temp["samples"]], ["10:00", "11:00", "12:00"])
        self.assertEqual(temp["samples"][0]["mean"], 20.0)
        self.assertEqual(temp["samples"][-1]["mean"], 21.4)
        self.assertIn("climate.th", history.await_args.kwargs["entity_ids"])


class HistoryTests(unittest.TestCase):
    def test_intervals_merge_and_clip(self):
        items = [
            {"s": "on", "lu": _t(9).timestamp()},   # før perioden
            {"s": "off", "lu": _t(10, 30).timestamp()},
            {"s": "on", "lu": _t(11).timestamp()},
            {"s": "on", "lu": _t(11, 20).timestamp()},  # attributtendring, fortsatt på
            {"s": "unavailable", "lu": _t(12).timestamp()},
            {"s": "on", "lu": _t(13).timestamp()},
        ]
        out = history_intervals(items, "on", _t(10), _t(14), now=_t(14))
        self.assertEqual(out, [
            {"start": "2026-12-02T10:00:00Z", "end": "2026-12-02T10:30:00Z"},
            {"start": "2026-12-02T11:00:00Z", "end": "2026-12-02T12:00:00Z"},
            {"start": "2026-12-02T13:00:00Z", "end": None},  # fortsatt på
        ])

    def test_heating_from_hvac_action(self):
        items = [
            {"s": "heat", "a": {"hvac_action": "idle"}, "lu": _t(10).timestamp()},
            {"s": "heat", "a": {"hvac_action": "heating"}, "lu": _t(10, 15).timestamp()},
            {"s": "heat", "a": {"hvac_action": "idle"}, "lu": _t(10, 45).timestamp()},
        ]
        out = history_intervals(items, "hvac_heating", _t(10), _t(12), now=_t(13))
        self.assertEqual(out, [{"start": "2026-12-02T10:15:00Z", "end": "2026-12-02T10:45:00Z"}])

    def test_samples_are_time_weighted_per_hour(self):
        items = [
            {"s": "heat", "a": {"current_temperature": 20.0}, "lu": _t(9).timestamp()},
            {"s": "heat", "a": {"current_temperature": 22.0}, "lu": _t(10, 45).timestamp()},
        ]
        out = history_samples(items, "attr:current_temperature", _t(10), _t(12))
        self.assertEqual(out, [
            {"start": "2026-12-02T10:00:00Z", "minutes": 60, "mean": 20.5, "min": 20.0, "max": 22.0},
            {"start": "2026-12-02T11:00:00Z", "minutes": 60, "mean": 22.0, "min": 22.0, "max": 22.0},
        ])


class GetLogsTests(unittest.IsolatedAsyncioTestCase):
    async def test_combines_statistics_and_history(self):
        now = _t(14, 30)
        ms = lambda dt: dt.timestamp() * 1000  # noqa: E731
        stats = AsyncMock(side_effect=[
            {"sensor.sw_batteri": [{"start": ms(_t(12)), "end": ms(_t(13)), "mean": 98.0, "min": 97.5, "max": 98.0}]},
            {},
        ])
        history = AsyncMock(return_value={"binary_sensor.pir": [
            {"s": "off", "lu": _t(12).timestamp()},
            {"s": "on", "lu": _t(14).timestamp()},
        ]})
        out = await get_logs([SWITCH, MOTION], AREAS, stats, history, _t(12), now, now)

        self.assertTrue(out["history_available"])
        logs = {log["id"]: log for log in out["logs"]}
        self.assertEqual(logs["dev-sw:measure_battery"]["samples"][0]["min"], 97.5)
        self.assertEqual(logs["dev-pir:alarm_motion"]["intervals"], [{"start": "2026-12-02T14:00:00Z", "end": None}])
        self.assertEqual(logs["dev-pir:alarm_motion"]["since"], "2026-12-02T12:00:00Z")
        self.assertEqual(history.await_args.kwargs["entity_ids"], ["binary_sensor.pir"])
        self.assertEqual([c.kwargs["period"] for c in stats.await_args_list], ["hour", "5minute"])
        self.assertNotIn("sensor.", str(out))
        self.assertNotIn("binary_sensor.", str(out))

    async def test_missing_history_integration(self):
        out = await get_logs([MOTION], AREAS, AsyncMock(return_value={}), AsyncMock(return_value=None),
                             _t(10), _t(12), _t(12))
        self.assertFalse(out["history_available"])
        self.assertEqual(out["logs"][0]["intervals"], [])


class RouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._orig = (main.ha.get_devices, main.ha.get_areas, main.ha.statistics_during_period,
                      main.ha.history_during_period, main.state_store)
        self._tmp = tempfile.TemporaryDirectory()
        main.state_store = GatewayStateStore(db_path=str(Path(self._tmp.name) / "gateway.db"))
        main.ha.get_devices = AsyncMock(return_value=[MOTION])
        main.ha.get_areas = AsyncMock(return_value=AREAS)

    async def asyncTearDown(self):
        (main.ha.get_devices, main.ha.get_areas, main.ha.statistics_during_period,
         main.ha.history_during_period, main.state_store) = self._orig
        self._tmp.cleanup()

    async def test_route(self):
        main.ha.statistics_during_period = AsyncMock(return_value={})
        main.ha.history_during_period = AsyncMock(return_value={})
        t = datetime.now(UTC)
        out = await main.get_insight_logs("system-primary", "admin", from_at=t - timedelta(hours=2), to_at=t)
        self.assertEqual({log["capability"] for log in out["logs"]}, {"alarm_motion", "measure_temperature"})

    async def test_rejects_inverted_range(self):
        t = datetime(2026, 12, 2, tzinfo=UTC)
        with self.assertRaises(HTTPException) as ctx:
            await main.get_insight_logs("system-primary", "admin", from_at=t, to_at=t - timedelta(hours=1))
        self.assertEqual(ctx.exception.status_code, 400)


if __name__ == "__main__":
    unittest.main()
