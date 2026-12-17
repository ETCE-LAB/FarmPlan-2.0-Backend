# ADR 0011: Field plant hardiness zone from coords.zone, cached per grid cell

- Date: December 17, 2026
- Status: accepted; implemented for Farm, Analysis and the Gateway Field response
- References: [ADR 0002](0002-persistence-and-reliable-workers.md), [ADR 0004](0004-storage-cache-and-adapter-ownership.md), [ADR 0010](0010-weather-archive-and-farm-outbox.md), [Analysis Service](../../services/analysis-service/README.md), [LEG-09/LEG-10](../legacy-feature-parity.md)

## Context

Each Field should store its plant hardiness zone. coords.zone returns a USDA zone, plus a country-specific zone where one exists (for example `Z8b` for Germany), for a coordinate. Its quota is 100 lookups per month without a key and 1,000 with a free key, at 10 requests per second. Beyond that, requests are refused, or billed if the account has a paid subscription. Repeated lookups for nearby Fields must not consume quota or store duplicates.

## Decision

1. **Farm** computes the Field point (centroid or interior point) and stores read-only Field properties: `hardinessZone`, `localHardinessZone` and `hardinessZoneStatus` (`pending`, `available`, `unavailable`, `failed`). On create, bulk import or a geometry change that moves the point, it resets them to `pending` and writes `field.location.changed` v1 to `farm_outbox` in the same transaction. Other edits keep the values.
2. **The relay** (Farm-owned) calls Analysis `GetHardinessZone` and writes the result back to the Field. It holds the Farm-row lock and only writes if the Field still has the event's point. `RESOURCE_EXHAUSTED` defers the event until the advertised reset without consuming an attempt. Permanent failures set the status to `failed`.
3. **Analysis** owns the coords.zone adapter. It caches results per 0.01° WGS84 cell (`hardiness_zone_cell`, including "no coverage") and queries at the cell centre. It records a provider-wide quota block (`provider_quota`) and makes no provider call while blocked. Only allow-listed services may call the RPC, because every cache miss consumes quota.
4. An optional free API key comes from the environment. The service never subscribes to the paid plan.

## Alternatives considered

- **Calling the provider in the Field request:** this couples user writes to an external quota and outages, which ADR 0002/0004 rule out. Rejected.
- **Caching per Field:** Fields of one Farm would consume quota repeatedly. Rejected.
- **The 0.25° weather grid:** too coarse, because zones change with relief over a few kilometres. A 0.001° grid would almost never share lookups. 0.01° (about 1 km) is a compromise that is documented and can be changed with a new cell prefix.
- **Polling or a dedicated hardiness worker in Analysis:** unnecessary, because the existing relay already provides asynchronous delivery with retries.

## Consequences

- Zones are eventually consistent (`pending` until delivered). Without a key, at most 100 new cells per month are resolved, and further Fields wait for the next quota period.
- This is a single representative point per Field. It is not the legacy polygon zone distribution (LEG-09/LEG-10), which still needs its own GeoTIFF analysis.
- coords.zone data is a modelled approximation. Consumers should show the attribution and the accuracy caveat.

## Open questions

- Whether to use a free API key in each environment, and who owns it.
- A UI for `failed`/`unavailable` and a manual retry endpoint.
- Whether the legacy GeoTIFF hardiness analysis remains required in addition (parity decision).

## Verification

- Tests cover the adapter (quota/reset parsing, per-second spacing, key header, validation), cached lookups over gRPC with real PostgreSQL (one provider call per cell, concurrent misses, no-coverage caching, quota block, error mapping, authorization), and Farm outbox events in the same transaction (create, bulk, unchanged-point patch, moved geometry).
- Relay tests cover write-back, the stale-location guard, lost-update protection, quota deferral without consuming attempts, permanent failure, deleted Fields and the backfill. Gateway tests cover the read-only response properties.
- An isolated live Compose run on December 17, 2026 resolved 3 Fields in 2 cells with 2 coords.zone requests (all `8b`/`Z8b` near Münster).
