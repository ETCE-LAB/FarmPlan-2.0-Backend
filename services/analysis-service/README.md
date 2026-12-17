# Analysis Service – weather archive and hardiness zones

First Analysis domain capability ([ADR 0010](../../docs/decisions/0010-weather-archive-and-farm-outbox.md)). When a Farm is saved with a location, Analysis keeps a **monthly climate archive** for that area. The archive covers January 2010 (the earliest month Bright Sky serves) through the last completed month, and it grows by one month after each month ends. Analysis also provides cached plant hardiness zone lookups for Fields (see [Hardiness zones](#hardiness-zones-coordszone), [ADR 0011](../../docs/decisions/0011-field-hardiness-zone.md)). Soil, geocoding, GIS and GeoTIFF analysis are not implemented.

## Flow

```text
Farm create/update / Field write (registered users only, enforced by the Gateway)
  └─ same PostgreSQL transaction: farms.location_lat/lon + farm_outbox "farm.location.changed"
       └─ farm-outbox-relay (at least once) ─ gRPC EnsureWeatherArchive (signed farm-service context)
            └─ weather_cell upsert by grid cell (idempotent; nearby Farms share one cell)
                 └─ analysis-weather-worker: Bright Sky /weather, 1 request per calendar year
                      └─ aggregate hourly → UTC months → weather_month (checkpoint per year)
```

## Location and deduplication

- **Farm location** is computed by Farm: the boundary's centroid in WGS84 longitude/latitude, or a guaranteed interior point for concave or multi-part shapes. Without a boundary, Farm uses the union of the independent Fields. Farms with neither have no location and trigger nothing. The free-text `location` is not geocoded.
- **Grid:** fixed 0.25° WGS84 cells (`grid0.25:<lat_index>:<lon_index>`, about 28 km × 17 km at 52°N). The provider is queried at the **cell centre**, so every Farm in a cell gets the same data. The data is fetched and stored only once, whichever user saved a Farm first.
- **Privacy:** Analysis stores no Farm ID, owner ID or exact Farm coordinate, only the cell. The outbox payload contains only latitude/longitude.

## Stored monthly values (`weather_month`)

The data comes from Bright Sky with `units=dwd` and `tz=Etc/UTC`, and is aggregated per UTC calendar month. It is chosen for agroforestry and planting decisions:

| Group | Columns |
| --- | --- |
| Temperature (°C) | `temperature_mean_c`, `temperature_min_c`, `temperature_max_c`, `daily_min_mean_c`, `daily_max_mean_c` |
| Thresholds (days) | `frost_days` (daily min < 0), `ice_days` (daily max < 0), `summer_days` (max ≥ 25), `hot_days` (max ≥ 30), `temperature_days` (days with enough data) |
| Growing season | `growing_degree_days_base5`, `growing_degree_days_base10` (daily mean above the base) |
| Water | `precipitation_mm`, `precipitation_days` (≥ 1 mm), `precipitation_max_day_mm`, `relative_humidity_mean_pct`, `dew_point_mean_c` |
| Radiation | `sunshine_hours`, `solar_kwh_m2`, `cloud_cover_mean_pct` |
| Wind (windbreak/treeline orientation) | `wind_speed_mean_kmh`, `wind_gust_max_kmh`, `wind_direction_prevailing_deg` (speed-weighted vector mean, "from" direction) |
| Other | `pressure_msl_mean_hpa` |
| Quality/provenance | `hours_in_month`, `coverage` (hourly observations per variable), `dwd_station_ids`, `max_station_distance_m`, `fetched_at` |

Hourly fields that are not stored: `visibility`, `condition`, `icon`, `wind_gust_direction`, and the forecast-only `precipitation_probability*`. Forecast records are never archived. Daily statistics use only UTC days with at least 20 hourly values. Monthly sums use all available hours, so check `coverage` before comparing months. A missing variable is `NULL`, never `0`. In recent months, for example, sunshine and solar can be missing from the provider. Months without any record get no row. About 200 rows per cell replace about 150,000 hourly records.

## Worker behaviour

- Claims one due cell with a `SKIP LOCKED` lease (`WEATHER_JOB_LEASE_SECONDS`). Several replicas are safe.
- Fetches only months after `fetched_through`, one request per calendar year, spaced by `WEATHER_REQUEST_INTERVAL_SECONDS`. Each year's months and the new checkpoint commit in one transaction, so a crash resumes at the last completed year, and redelivery upserts identical rows.
- HTTP: timeout `WEATHER_HTTP_TIMEOUT_SECONDS`, bounded retries with backoff and a capped `Retry-After` for 408/429/5xx/network errors, a 16 MB response limit, and payload shape validation. Raw provider bodies are never logged or stored.
- HTTP 404 ("No sources match your criteria", no DWD station within `WEATHER_MAX_DISTANCE_M`) means no data, not an error. A cell with no months at all becomes `no_coverage`. This is expected outside Germany, because DWD observations focus on Germany.
- Failures are stored as sanitized codes (`provider_unavailable`, `provider_rejected`, `invalid_response`, `response_too_large`, `storage_error`, `internal_error`, `attempts_exhausted`). Retries back off from 1 min to at most 6 h. After `WEATHER_JOB_MAX_ATTEMPTS`, or right away on a rejection, the status becomes `failed`.
- **Recovery:** a later save of any Farm in the same cell re-queues a `failed` cell, after `WEATHER_FAILED_RESET_COOLDOWN_SECONDS`. Operators can re-queue manually: `UPDATE weather_cell SET status='pending', attempts=0, next_attempt_at=now() WHERE status='failed';`
- **Refresh:** a `complete` cell becomes due again `WEATHER_REFRESH_DELAY_DAYS` after the next month ends. It then appends only the new months. Months that are already stored are not re-fetched when DWD later replaces "recent" data with "historical" data.

## gRPC contract

[`analysis/v1/analysis.proto`](../../packages/api-contracts/proto/analysis/v1/analysis.proto):

- `EnsureWeatherArchive(lat, lon)` accepts only allow-listed service contexts (`ANALYSIS_ALLOWED_SERVICES`, default `farm-service`). Users, guests and other services get `PERMISSION_DENIED`, and a missing or forged context gets `UNAUTHENTICATED`. It is idempotent and reports `created` only once per cell.
- `GetMonthlyWeather(lat, lon, from_month, to_month)` is for allow-listed services or registered users; guests are denied. **No Gateway HTTP route exists yet.**

Every archive carries the attribution `Source: Deutscher Wetterdienst (DWD), retrieved via Bright Sky (brightsky.dev)`. The [DWD terms of use](https://www.dwd.de/EN/service/legal_notice/legal_notice.html) apply, and any consumer that displays the data must show this attribution.

## Configuration

| Variable | Default | Notes |
| --- | --- | --- |
| `ANALYSIS_DATABASE_URL` | required | Own database/role (`scripts/init_analysis_db.sh`) |
| `INTERNAL_AUTH_SECRET` | dev value in development/test | ≥ 32 bytes; must be unique in production |
| `ANALYSIS_ALLOWED_SERVICES` | `farm-service` | Comma-separated service subjects allowed to register archives and look up zones |
| `HARDINESS_PROVIDER_BASE_URL` | `https://coords.zone` | `https` is required outside development/test |
| `HARDINESS_API_KEY` | empty | Optional free-tier key, sent as a Bearer token; never logged or printed |
| `HARDINESS_HTTP_TIMEOUT_SECONDS` / `HARDINESS_MIN_INTERVAL_SECONDS` | `10` / `0.15` | Per-process spacing keeps requests under 10 per second |
| `WEATHER_PROVIDER_BASE_URL` | `https://api.brightsky.dev` | `https` is required outside development/test |
| `WEATHER_ARCHIVE_START` | `2010-01` | Must not be earlier than `2010-01` |
| `WEATHER_REQUEST_INTERVAL_SECONDS` | `1` | Politeness delay between provider requests |
| `WEATHER_MAX_DISTANCE_M` | `50000` | Bright Sky `max_dist` |
| `WEATHER_HTTP_TIMEOUT_SECONDS` / `WEATHER_HTTP_MAX_RETRIES` | `30` / `3` | Per request |
| `WEATHER_JOB_MAX_ATTEMPTS` / `WEATHER_JOB_LEASE_SECONDS` | `5` / `300` | Per cell |
| `WEATHER_WORKER_POLL_SECONDS` / `WEATHER_REFRESH_DELAY_DAYS` | `10` / `3` | |
| `WEATHER_FAILED_RESET_COOLDOWN_SECONDS` | `3600` | |

## Tests

```sh
ANALYSIS_TEST_DATABASE_URL=postgresql://postgres:<pw>@<host>:5432/postgres python -m pytest -q services/analysis-service/tests
```

Each PostgreSQL test creates and drops its own database. Without `ANALYSIS_TEST_DATABASE_URL`, the tests fall back to `FARM_TEST_DATABASE_URL` or `CATALOG_TEST_DATABASE_URL`, and are skipped if none is set. Provider tests use a fake opener and fake provider, so no live calls are made. Coverage includes:

- grid edges and axis order
- aggregation: thresholds, gaps, forecast exclusion, duplicates
- the HTTP retry, 404, size and sanitization paths
- configuration guards
- gRPC authorization: service, user, guest, forged context
- concurrent registration
- year chunking, checkpoint resume after a simulated crash, and lost leases
- the hardiness adapter (quota/reset parsing, rate spacing, Bearer key, zone validation) and cached lookups (one provider call per cell, concurrent misses, quota block, error mapping)
- bounded failures, cooldown re-queue, `no_coverage`, graceful release, and the monthly refresh

## Hardiness zones (coords.zone)

- **Trigger:** Farm writes `field.location.changed` (the Field's centroid, or an interior point) in the same transaction as a Field create, bulk import or geometry change. The relay calls `GetHardinessZone` and writes `hardinessZone`, `localHardinessZone` and `hardinessZoneStatus` back into the Field. The write-back holds the Farm-row lock and is skipped if the Field was deleted or moved in the meantime.
- **Deduplication:** results are cached in `hardiness_zone_cell` per 0.01° cell (about 1.1 km × 0.7 km at 52°N) and queried at the cell centre. A cached cell never calls the provider again, whichever Field or user asks. Fields of one Farm usually share one or a few cells. Zones come from 30-year climate normals, so cache entries do not expire. Delete a row to force a new lookup.
- **Quota:**
  - coords.zone allows 100 lookups per month without a key, 1,000 with a free key, and at most 10 per second.
  - A refusal (`429` with `X-RateLimit-Remaining: 0`) stores `provider_quota.blocked_until` from `X-RateLimit-Reset`, capped at 32 days. No provider call is made until then.
  - The RPC returns `RESOURCE_EXHAUSTED` with trailing metadata `retry-after-seconds`, and the relay defers the event until then without consuming an attempt.
  - Short per-second 429s are retried with backoff.
  - Requests over the quota are refused, not billed, unless someone subscribes the key's account to the paid plan. This service never does that.
- **Errors:** transient provider failures return `UNAVAILABLE`. A rejected key or request returns `FAILED_PRECONDITION` (`provider_unauthorized`, `provider_rejected`). Both are retried by the relay with bounded attempts, after which the Field status becomes `failed`. Invalid zone strings from the provider are rejected (`invalid_response`).
- **Field status values:**
  - `pending`: lookup queued.
  - `available`: a USDA zone is set; a local zone is set where the country has its own system, for example `Z8b` in Germany.
  - `unavailable`: the provider has no zone there, such as over the ocean.
  - `failed`: delivery exhausted or rejected.
  - `null`: the Field was saved before this feature. Queue those with `python -m farmplan_farm.outbox_relay backfill-hardiness [limit]`, keeping the monthly quota in mind.
- **Accuracy:** coords.zone states that zones are modelled approximations and not official publications. Show the attribution and do not use the zone as the only basis for safety-critical decisions.

## Limits and open points

- The hardiness zone is a single point value per Field. It does not replace the legacy GeoTIFF polygon analysis (zone distribution and dominant zone, LEG-09/LEG-10).

- No Gateway route or UI consumer yet. `GetMonthlyWeather` is ready for one.
- The gateway `/health` still checks Analysis liveness only, not its readiness diagnostics.
- Daily boundaries are UTC days, not local days.
- The centroid is planar in degrees. This is accurate at Farm scale, but not suitable for global or polar shapes.
- The caller-context code is duplicated from Catalog (`auth.py`) and the Gateway (`caller_context.py` in Farm). It should move to a shared package.
