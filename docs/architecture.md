# Architecture

[Index](README.md) · [Roadmap](roadmap.md) · [Service boundaries](decisions/0001-service-boundaries.md)

## Verified current state

| Component | Actually present |
| --- | --- |
| `services/api-gateway` | FastAPI, versioned HTTP routes, bearer authentication through Identity, module/guest access control, and Farm and Catalog gRPC clients. Catalog calls carry a signed caller context ([ADR 0007](decisions/0007-catalog-database-and-internal-caller-context.md)). |
| `services/identity-service` | gRPC for registration, login, guest identities, profile/token validation, refresh rotation/logout, profile updates, password changes, and self-deletion; PostgreSQL users and hashed refresh sessions. See [Identity lifecycle](../services/identity-service/README.md). |
| `services/farm-service` | Owner-scoped farm CRUD over gRPC; a `farms` table with JSONB data. Independent Field CRUD and atomic bulk import with WGS84 topology/measurement validation, a service-owned `fields` migration, and an ephemeral development JSON adapter. Legacy embedded fields remain unmigrated; membership beyond sole ownership is not implemented. |
| `services/catalog-service` | gRPC plant catalog with its own database and role: Bronze/job-local staging/Silver/Gold, Trefle JSON and Treeline fixture CSV import, atomic fenced promotion, immutable versions, search, keyset pagination, private profiles and moderated identity/property contributions. Published REST reads include overview, facets, completeness, external IDs and version diff. See [Catalog documentation](catalog/README.md) and [ADR 0008](decisions/0008-catalog-publication-safety.md); generic outbox delivery and verified legacy parity remain open. |
| `services/analysis-service` | gRPC weather archive with its own database and role plus a separate `analysis-weather-worker`: grid-deduplicated (0.25°) monthly aggregates of hourly DWD observations from Bright Sky since 2010, registered by Farm through its outbox. It also resolves Field plant hardiness zones from coords.zone, cached per 0.01° cell with quota protection ([ADR 0011](decisions/0011-field-hardiness-zone.md)). Soil/Geocoding/GIS/GeoTIFF analysis is not implemented. See [Analysis Service](../services/analysis-service/README.md) and [ADR 0010](decisions/0010-weather-archive-and-farm-outbox.md). |
| `services/planning-service`, `media-service` | Directory structure; Compose starts the shared gRPC health process for each, not a domain implementation. |
| `services/background-worker` | Prepared directories, no worker code or Compose service. |
| `packages/api-contracts` | Versioned Protobuf contracts for Identity, Farm, Catalog, and Analysis. |
| `packages/observability` | Shared bounded gRPC health diagnostics used by Identity, Farm and Catalog; no shared request/job tracing or exporter integration. |
| Infrastructure | PostgreSQL/PostGIS 16/3.4 and Redis 7 in Compose. Identity and Farm use the same database and credentials; Catalog uses its own database and login role on the same instance. Redis is running but is not integrated into the reviewed domain paths. |

[Compose](../infra/compose.yaml) runs Identity and Farm migrations as one-off tasks. By default, the gateway publishes port `8000`, PostgreSQL `5433`, and Redis `6380`, all bound to loopback. Internal gRPC services use port `50051` without host publication. Connections currently use unencrypted internal gRPC; production hardening has not been demonstrated.

The [Farm migration](../services/farm-service/migrations/001_create_farms.sql) creates the farm table and index; migration `002_create_fields.sql` adds independent Fields with a Farm deletion cascade. Migration `003_farm_location_outbox.sql` adds the computed Farm location and `farm_outbox`; [Farm writes](../services/farm-service/src/farmplan_farm/location.py) that change the location insert a `farm.location.changed` event in the same transaction, and the service-owned `farm-outbox-relay` delivers it at least once to Analysis (ADR 0010). Catalog writes `catalog_outbox` events transactionally, but there is no Catalog outbox processing, or implemented external analysis, GeoTIFF, object-storage, or CDN adapter. Gateway module enablement is not evidence of these capabilities.

Auth, user, and module responses now use camelCase and explicit response models. Gateway errors use a shared envelope; refresh credentials use an HttpOnly cookie. See [Gateway compatibility and security policy](../services/api-gateway/README.md). Farm HTTP now exposes typed direct resources, pagination, individual GET, PATCH, and DELETE 204. A development-only JSON seed adapter is available; PostgreSQL remains the default. Polygon boundaries and independent Fields are implemented, including containment checks, geodesic metrics, and Field deletion cascades. Planning counts and cross-service deletion are still unavailable; see the [Farm service limitations](../services/farm-service/README.md). Optional user settings and cross-service account-deletion cleanup remain unimplemented. Coverage includes unit/mock tests and Farm/Field loopback gRPC; live PostgreSQL migrations, concurrency, and deployed-stack acceptance remain unverified. Farm summaries now count only independent Fields; legacy embedded records are retained but excluded until an explicit migration.

The global authenticated `GET /api/v1/overview` is independent of module enablement, has its own OpenAPI group, and is intended for future cross-domain statistics. It currently uses Identity verification and a dedicated Farm gRPC aggregate to return owner-scoped `farmCount` and independent `fieldCount`. The public `/health` endpoint (renamed from `/healthz`, which now returns `404`) concurrently aggregates standard gRPC liveness and service-owned readiness diagnostics for Identity, Farm and Catalog; Planning, Analysis and Media retain process-only checks. It preserves per-service statuses and returns HTTP `503` if any service is unavailable or not ready, otherwise `200`. An additive `details` map reports sanitized database/schema states, monotonic uptime, UTC check timestamps, component/RPC latencies and storage persistence mode. Shared hooks live in `packages/observability`, with an additive versioned diagnostics contract under `packages/api-contracts`. Checks are bounded to 300 ms each inside a one-second gateway deadline and perform no cross-service SQL or domain-record reads. Farm's development JSON mode is explicitly ephemeral. These signals do not verify domain workflows, worker progress or placeholder capabilities. Guests are denied access to overview; no Catalog statistics or embedded legacy Fields are included. Compose migration tasks discover all SQL files in each service directory, including Identity sessions, and rerun the current repeatable migrations against existing volumes. Live database upgrade validation remains outstanding.

The December Catalog safety and progress follow-ups require all migrations through `004_publication_progress.sql` before updated services/workers; readiness checks schema marker `4`. Claim-scoped operational publication progress commits on a separate connection without releasing the atomic catalog transaction or granting lease authority. Silver mutations, resolution and publication share a transaction lock; failed/dry-run imports remain isolated from shared data. Catalog performs no automatic license checks: no incoming dataset/source exclusion and no shared-provenance/history or final publication license gate. Source/dataset `redistribution_allowed`, license and attribution metadata and provenance remain unchanged; operators are responsible for licensing compliance, and no legal right is granted. Historical exclusion report fields and issues remain compatible for older jobs; new imports produce no license exclusions. Previously succeeded excluded jobs require a new import job, not automatic resume. Identity, authentication/authorization, moderation, transaction/lease fencing and record-quality safety remain unchanged. The license-policy change requires rebuilding Catalog service and worker, adds no migration or dependency, and includes no rollout. Anonymous Catalog reads have bounded per-process peer/global quotas; the Gateway image disables forwarded-header rewriting. These controls do not establish distributed quotas, internal TLS, real licensing rights or deployed acceptance. See [remaining review work](catalog/review-follow-up.md).

## Target architecture – not yet fully implemented

The following diagram is a **target design**, not a depiction of fully operational integrations. In particular, all outbox/worker paths and domain paths for Analysis, Planning, and storage are goals. PostgreSQL nodes represent logical service ownership, not a decision to use separate physical servers.

```mermaid
flowchart TD
    Client[Client] --> Gateway[api-gateway: FastAPI]
    Gateway --> Identity[identity-service]
    Gateway --> Farm[farm-service: Farm and Field]
    Gateway --> Catalog[catalog-service]
    Gateway --> Analysis[analysis-service]
    Gateway --> Media[media-service]
    Gateway --> Redis[Redis: planned integration]

    Identity --> IdentityDB[PostgreSQL: Identity data]
    Farm --> FarmDB[PostgreSQL: Farm data and own outbox]
    Catalog --> CatalogDB[PostgreSQL: Catalog data and own outbox]
    FarmDB -. outbox processing: target .-> Worker[background-worker: target]
    CatalogDB -. outbox processing: target .-> Worker
    Worker -. internal jobs: target .-> Planning[planning-service: Placement Optimizer]
    Worker -. internal jobs: target .-> Analysis
    Worker -. internal jobs: target .-> Media
    Planning --> PlanningDB[PostgreSQL: Planning data]
    Analysis --> External[External Soil, Weather, Geocoding, and GIS APIs]
    Analysis --> GeoTIFF[GeoTIFF Storage]
    Analysis --> AnalysisDB[PostgreSQL: Analysis data]
    Media --> Objects[Media Object Storage and CDN]
    Media --> MediaDB[PostgreSQL: Media metadata]
    Gateway -. API telemetry: target .-> Obs[Observability]
    Identity -. API telemetry: target .-> Obs
    Farm -. API telemetry: target .-> Obs
    Catalog -. API telemetry: target .-> Obs
    Planning -. API telemetry: target .-> Obs
    Analysis -. API telemetry: target .-> Obs
    Media -. API telemetry: target .-> Obs
    Worker -. worker telemetry: target .-> Obs
```

## Target rules for data and processing

- The gateway remains the public HTTP boundary; domain logic and data ownership belong to the responsible services. Internal interfaces are versioned in `packages/api-contracts`.
- Farm and Catalog store a relevant domain change and its outbox entry **in the same local PostgreSQL transaction**. A failed commit must leave neither a partial domain change nor an orphaned job.
- The worker is intended to process service-owned outboxes and delegate domain work to Planning, Analysis, or Media. Delivery mechanisms, access permissions, and acknowledgment remain undecided; this does not permit general access to other services' domain tables.
- Retries and process termination must be handled: idempotent processing, bounded retries, and visible, actionable permanent failures are goals. No exactly-once guarantee is claimed.
- Planning owns the Placement Optimizer and its rules. Analysis owns external analysis adapters and GeoTIFF processing. Media owns media metadata and object/CDN adapters. The generic worker does not take ownership of these domains.
- PostgreSQL stores service-owned domain data/metadata; GeoTIFFs and media objects have their own storage responsibilities. Redis replaces neither PostgreSQL nor the transactional outbox; its specific role remains open.
- Shared logging, metrics, and tracing hooks belong in `packages/observability`, deployment configuration in `infra/observability`. API requests and asynchronous jobs should be correlatable; secrets and sensitive data must not enter telemetry.

## Intentionally open

The outbox schema, event names/versions, polling versus other delivery mechanisms, need for a broker, retry limits, scheduling, tenant/membership model, Redis usage, physical database separation, storage/CDN providers, external API providers, retention, specific optimization rules, and observability stack are undecided. Contracts and security/operational requirements must be clarified before implementation; see the [roadmap](roadmap.md).
