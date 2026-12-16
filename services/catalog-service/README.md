# catalog-service

The FarmPlan plant catalog: imported reference datasets (Trefle JSON and a Treeline CSV fixture contract), normalized property observations with provenance, immutable published catalog versions, search, user plants, and moderated contributions. It exposes gRPC (`farmplan.catalog.v1.CatalogService`), and the API Gateway provides REST under `/api/v1/catalog`.

Full documentation: [docs/catalog](../../docs/catalog/README.md). Design decision: [ADR 0007](../../docs/decisions/0007-catalog-database-and-internal-caller-context.md).

## Layout

| Path | Content |
| --- | --- |
| `src/farmplan_catalog/main.py` | gRPC server, health/readiness, graceful shutdown, metrics |
| `src/farmplan_catalog/service.py` | RPC implementations, authorization, error mapping |
| `src/farmplan_catalog/queries.py` / `writes.py` | Gold reads, search, filters / user plants and contributions |
| `src/farmplan_catalog/read_models.py` | Published overview, options, completeness, external IDs and version diffs |
| `src/farmplan_catalog/synchronization.py` | Lock order shared by mutations, resolution and publication |
| `src/farmplan_catalog/pipeline.py`, `jobs.py`, `worker.py`, `cli.py` | Import, reprocess, reindex jobs; worker; admin CLI |
| `src/farmplan_catalog/silver.py`, `resolver.py`, `resolution.py`, `versioning.py` | Silver upserts, conflict resolution, version publication and retention |
| `src/farmplan_catalog/adapters/` | Streaming dataset adapters (`trefle`, `treeline`) |
| `src/farmplan_catalog/properties.py`, `sources.py`, `normalize.py` | Property registry, built-in sources, value normalization |
| `src/farmplan_catalog/auth.py`, `tokens.py` | Signed caller context, pagination tokens |
| `migrations/` | Repeatable SQL migrations (`002` is generated from the registry) |
| `tests/` | Unit, pipeline and gRPC tests (PostgreSQL via `CATALOG_TEST_DATABASE_URL`) |
| `benchmarks/benchmark.py` | Query latency benchmark |

## Quick start

```sh
docker compose -f infra/compose.yaml up -d --build
docker compose -f infra/compose.yaml run --rm catalog-admin check
```

Import instructions, configuration and the CLI reference are in [operations](../../docs/catalog/operations.md); tests and benchmarks in [testing](../../docs/catalog/testing.md). Apply migration `003_import_safety.sql` before updated code. Imports stage normalized inputs before atomic promotion/publication. Unverified source/dataset redistribution permission blocks publication; `skipPublish` is an isolated dry run. See [review follow-up](../../docs/catalog/review-follow-up.md) for rollout constraints and remaining work; real legacy parity is not established.

## Health and diagnostics

The shared `DiagnosticHealth` is the only registration for standard
`grpc.health.v1.Health` and `farmplan.health.v1.DiagnosticsService`. Standard service
`""` is process liveness. The descriptor-derived name
`farmplan.catalog.v1.CatalogService` runs a fresh diagnostic report for readiness.
Diagnostics return uptime, a UTC check timestamp, and independent `database` and
`schema` results, not catalog/user counts or payloads. Fixed details are the strings
`storageBackend=postgres` and `persistent=true`.

The database check executes read-only `SELECT 1`. The schema check requires exactly
schema marker **`3`** and verifies current Bronze, Silver, Gold, contribution, job,
outbox, and import-safety tables/selected required columns with `LIMIT 0` queries.
Only the fixed schema marker is read; domain records are not scanned. A reachable
database with a missing migration/table/column reports `database=ok` and
`schema=error`. Apply migrations through `003_import_safety.sql` before rollout.
These probes do not verify every column, index, constraint, trigger, write privilege,
publication eligibility, or full catalog functionality.

The existing `check_ready` polling loop still updates internal active-version,
plant-count, relation-size and pool metrics. These statistics remain in the metrics
path and are **not included in diagnostic reports**. Polling also publishes fresh
diagnostic readiness for standard health watchers, without registering a second
health servicer. Direct readiness requests do not wait for the polling interval or
run the statistics query.

Each diagnostic check runs concurrently with its own 0.3-second total deadline,
including pool acquisition; acquisition and SQL commands also have explicit timeouts.
Failures expose only `check_failed` or `timeout`, never raw exceptions/connection
strings. Cancellation releases acquired resources. Shutdown permanently marks both
liveness and readiness `NOT_SERVING`, stops the polling task, and sets the internal
ready metric to zero before draining RPCs and closing the pool. Neither an in-flight
poll nor later successful probes can revive serving state.

Run `python -m pytest -q services/catalog-service/tests/test_catalog_health.py services/catalog-service/tests/test_readiness.py`.
The real migration test uses `CATALOG_TEST_DATABASE_URL` with database-creation
privileges on a disposable test server; it creates and removes only its uniquely
named database and checks partial migrations and missing current columns.

## Regenerating reference data

After changing `properties.py` or `sources.py`:

```sh
PYTHONPATH=src python -m farmplan_catalog.properties --emit-sql > migrations/002_reference_data.sql
```

A unit test fails when the registry and the migration diverge.
