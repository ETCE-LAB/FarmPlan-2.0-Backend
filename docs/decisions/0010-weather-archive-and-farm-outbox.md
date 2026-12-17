# ADR 0010: Grid-deduplicated monthly weather archive and the Farm outbox

- Date: December 17, 2026
- Status: accepted; implemented for Farm and Analysis
- References: [ADR 0002](0002-persistence-and-reliable-workers.md), [ADR 0004](0004-storage-cache-and-adapter-ownership.md), [ADR 0007](0007-catalog-database-and-internal-caller-context.md), [Analysis Service](../../services/analysis-service/README.md), [LEG-16](../legacy-feature-parity.md)

## Context

When a registered user saves a Farm, FarmPlan should hold historical weather for that location. The legacy frontend used Bright Sky directly (LEG-16). Bright Sky serves hourly DWD observations from 2010-01-01 onwards, free of charge and without an API key. It has no monthly endpoint. One location holds about 150,000 hourly records for 2010–2026. Farms of different users are often close together, and the same data must not be fetched or stored twice. ADR 0004 places weather adapters in Analysis, and ADR 0002 requires external or long work to run in workers, triggered through a transactional outbox.

## Decision

1. **Farm computes the location** inside the transaction that changes a boundary or, for Farms without a boundary, its independent Fields. The location is the centroid, or a guaranteed interior point if the centroid falls outside the shape. Farm stores it in `farms.location_lat/location_lon` and writes a `farm.location.changed` v1 event (payload: latitude/longitude only) to `farm_outbox` in the **same transaction**, but only when the point changes.
2. **`farm-outbox-relay`** is a service-owned Farm process. It delivers events at least once with `SKIP LOCKED` leases, bounded exponential retries and a visible `failed` state. It calls Analysis `EnsureWeatherArchive` with a signed `farm-service` service context (ADR 0007).
3. **Analysis deduplicates by a fixed 0.25° WGS84 grid cell.** It queries the provider at the cell centre and stores no Farm, owner or exact coordinate. Registration is an idempotent upsert, so a second Farm in the same cell causes no provider request.
4. **Monthly aggregation only.** The worker fetches one calendar year per request and stores UTC-month aggregates with per-variable coverage and station provenance. Each year commits together with its checkpoint. A completed cell is re-claimed monthly to append the new month.
5. Analysis has its own database and login role (`farmplan_analysis`), like Catalog.
6. Guests never reach Farm writes: the Gateway denies them. Archive registration accepts only allow-listed service callers, never users.

## Alternatives considered

- **Archive per Farm:** this duplicates data and provider load for neighbouring Farms, and links weather rows to users. Rejected.
- **Deduplicate by nearest DWD station:** this needs an extra provider lookup before the key is known. Bright Sky also blends fallback stations per hour, so a station key does not capture what is actually returned. A deterministic grid works offline and is easy to explain. Rejected.
- **Finer grid (0.1°):** more cells, and therefore more duplicate fetches of the same station data, for no gain in monthly climate statistics. A coarser grid (0.5°) blurs relief effects. 0.25° matches common reanalysis resolution.
- **Storing hourly data:** about 750 times more rows, and no current consumer needs it. Rejected; it can be re-derived from the provider if needed later.
- **Fetching in the Farm request or in the Gateway:** this violates ADR 0002 and ADR 0004 (latency, provider outages, ownership). Rejected.
- **Generic background worker:** not implemented yet. A service-owned relay is allowed by ADR 0002 and can be replaced later.

## Consequences

- Farm writes gain one indexed outbox insert, and only when the location changes. A Farm deletion does not delete the shared weather archive.
- Weather data is eventually consistent. A new cell takes about 17 provider requests, roughly 1.5 minutes at the default 1 s spacing.
- Two farms near a cell border can use different cells. This is accepted and bounded by the grid size.
- Monthly sums depend on provider coverage, which consumers must check. Recent months may lack sunshine and solar values.
- The DWD terms require source attribution wherever the data is displayed.

## Open questions

- A Gateway HTTP route and UI for `GetMonthlyWeather`, and whether Farm resources should expose the computed location.
- Re-fetching recent months after DWD publishes quality-controlled "historical" data.
- Extracting the duplicated caller-context code into a shared package, plus key rotation.
- Readiness of Analysis in the Gateway `/health` aggregate, and metrics for relay and worker backlog.

## Verification

- Real PostgreSQL tests cover:
  - the atomicity of Farm and outbox writes, including rollback
  - relay success, retry, permanent and exhausted failures, and lease-expiry redelivery
  - deduplicated and concurrent registration
  - year chunking, crash resume and lost leases
  - bounded failures and cooldown re-queue, `no_coverage`, and the monthly refresh
- An isolated Compose run on December 17, 2026 used the live Bright Sky API. Three Farms of three users in one cell produced three dispatched events, one archive, 17 provider requests and 203 months (2010-01 to 2026-11). The third Farm caused no provider request.
- Not verified: GitHub CI, production deployment, and long-term operation of the refresh schedule.
