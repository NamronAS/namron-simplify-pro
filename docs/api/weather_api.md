# Weather API

This document describes the app-facing weather contract exposed by the API Gateway.

## Endpoint

`GET /systems/{systemId}/weather/overview`

Query parameters:
- `hours` - optional, default `12`
- `days` - optional, default `7`

This is the preferred weather endpoint for the app. It returns current weather, hourly forecast, and daily forecast in a single response.

## Response shape

Top-level object:

- `current` - current weather snapshot
- `hourly` - hourly forecast list
- `daily` - daily forecast list

## `current`

Fields:
- `condition`
- `icon_code`
- `temperature_c`
- `apparent_temperature_c`
- `wind_mps`
- `wind_gust_mps`
- `wind_deg`
- `humidity_percent`
- `pressure_hpa`
- `visibility_km`
- `ozone`
- `precipitation_mm`
- `precipitation_probability_percent`
- `cloud_coverage_percent`
- `dew_point_c`
- `uv_index`
- `updated_at`
- `source_entity`
- `temperature_unit`
- `wind_speed_unit`
- `pressure_unit`
- `visibility_unit`
- `extra_attributes`

## `hourly[]`

Each entry includes:
- `at`
- `condition`
- `icon_code`
- `temperature_c`
- `apparent_temperature_c`
- `rainfall_mm`
- `wind_mps`
- `wind_gust_mps`
- `wind_deg`
- `humidity_percent`
- `pressure_hpa`
- `precipitation_probability_percent`
- `cloud_coverage_percent`
- `dew_point_c`
- `uv_index`
- `extra_attributes`

## `daily[]`

Each entry includes:
- `date`
- `condition`
- `icon_code`
- `min_temp_c`
- `max_temp_c`
- `rainfall_mm`
- `wind_mps`
- `wind_gust_mps`
- `wind_deg`
- `humidity_percent`
- `pressure_hpa`
- `precipitation_probability_percent`
- `cloud_coverage_percent`
- `dew_point_c`
- `apparent_temperature_c`
- `uv_index`
- `sunrise_at`
- `sunset_at`
- `extra_attributes`

## Notes

- The app should use this endpoint instead of calling `weather/current`, `weather/hourly`, `weather/daily`, or `weather/raw` directly.
- `apparent_temperature_c` is exposed by the gateway when available from Home Assistant weather data.
- `sunrise_at` and `sunset_at` come from `sun.sun`'s `next_rising`/`next_setting`, matched onto whichever daily entry's `date` they actually fall on. `sun.sun` only ever reports the single next occurrence of each, so across a multi-day `daily[]` list at most one entry gets `sunrise_at` and at most one (possibly a different one) gets `sunset_at` - there is no per-day sunrise/sunset for the rest of the week from this source. A full week of sun times would need a proper sun-position calculation (e.g. the `astral` library) rather than `sun.sun`.
- Hourly/daily forecast data comes from the `weather.get_forecasts` service (`type: hourly` / `type: daily`), not the weather entity's state attributes - HA deprecated and removed `attributes.forecast` (2023.9+). If the configured weather entity doesn't support a given forecast type (see its `supported_features` bitmask), that list comes back empty and the app falls back to placeholder data.
- `current.precipitation_probability_percent`: many weather integrations (met.no included) never put `precipitation_probability` on the entity's current state at all - it only exists per-item in the forecast data. When that's the case, the gateway falls back to whichever hourly forecast entry is closest to now (then to today's daily entry) instead of returning `null`.
- Old weather endpoints may remain available for compatibility, but they are no longer the preferred integration surface.

## Change log

- 2026-08-20: Fixed hourly/daily forecasts silently returning empty (and falling back to
  hardcoded placeholder data - flat 35% precipitation probability, fake min/max temperatures)
  because `ha_client.py` read the forecast from the weather entity's `attributes.forecast`,
  which HA removed in favor of the `weather.get_forecasts` service. Also fixed `sunrise_at`/
  `sunset_at` being nulled out whenever they didn't fall on "today" - `next_rising` after
  today's sunrise has already happened is legitimately tomorrow's, not missing data. Also
  fixed `current.precipitation_probability_percent` always coming back `null` for
  integrations (met.no included) that don't expose `precipitation_probability` on the
  current entity state - the gateway now falls back to the nearest forecast entry.
- 2026-08-12: Added consolidated `weather/overview` contract for app consumption.
