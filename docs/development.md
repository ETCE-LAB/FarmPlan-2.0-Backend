# Development

[Index](README.md) · [Architecture](architecture.md)

All commands refer to the project root `FarmPlan-2.0-Backend`, not `backend-next/` as named in the existing root README. No installation was performed for this documentation.

## Previously executed read-only checks

```sh
docker compose version
docker compose -f infra/compose.yaml config --quiet
docker compose -f infra/compose.yaml config --services
python3 --version
python3 -m pytest --version
git --no-optional-locks status --short
```

Recorded results on November 5, 2026: Docker Compose `2.40.3+ds2-0ubuntu2`, valid Compose configuration, Python `3.14.8`, pytest `9.1.1`. The `python` command is unavailable in this environment; use `python3` here. An installed pytest version proves neither complete test dependencies nor a compatible service runtime. These are previously recorded checks, not a claim that this translation reran them.

Compose contains `postgres`, `redis`, `identity-migrations`, `identity-service`, `farm-migrations`, `farm-service`, `api-gateway`, `catalog-db-init`, `catalog-migrations`, `catalog-service`, `catalog-worker`, `catalog-admin` (profile `catalog-admin`), `planning-service`, `analysis-service`, and `media-service`. It does not yet contain a `background-worker`.

## Working commands checked against configuration/code – not executed

The following commands have been checked against existing files but **have not been confirmed by runtime/integration testing**. They require Docker or an appropriately prepared Python environment. No dependencies were installed or containers started here.

```sh
docker compose -f infra/compose.yaml up --build -d
docker compose -f infra/compose.yaml ps
docker compose -f infra/compose.yaml logs api-gateway identity-service farm-service
curl --fail http://localhost:8000/health
docker compose -f infra/compose.yaml down
```

`up --build` may download images and packages and create containers/volumes. The two migration tasks run before their services and modify the local database. `down` stops the stack and preserves volumes. **`down -v` would delete PostgreSQL and Redis data** and is not a normal shutdown step.

Default endpoints from [Compose](../infra/compose.yaml): gateway `http://localhost:8000`, interactive API documentation `http://localhost:8000/docs` in development mode, PostgreSQL `127.0.0.1:5433`, and Redis `127.0.0.1:6380`. Internal gRPC addresses use Compose service names and port `50051`. `/health` checks the gateway and all six configured microservices (Identity, Farm, Catalog, Planning, Analysis, Media) concurrently, with a one-second deadline per service. Identity, Farm and Catalog supply service-owned database/schema readiness diagnostics as well as standard gRPC liveness. Planning, Analysis and Media still expose process liveness only. It returns HTTP `200` with `status: ok` only when every service is healthy; otherwise HTTP `503` with `status: error`. The existing `services` map retains `ok`, `unavailable`, or `not_serving`. The additive `details` map contains Identity/Farm/Catalog liveness, readiness, uptime, UTC check timestamps, RPC/component latency, database/schema results and storage persistence mode. The public response is not cached and exposes neither internal addresses, exception details, user counts nor domain records. See [Gateway health diagnostics](../services/api-gateway/README.md#health-diagnostics) for the contract and troubleshooting. Readiness is not proof of successful domain workflows or Catalog worker progress. Interactive API documentation is disabled under `APP_ENV=production`.

A configuration template is available in [`.env.example`](../.env.example); the variables and defaults in Compose are authoritative. To explicitly load a previously prepared local `.env`:

```sh
docker compose --env-file .env -f infra/compose.yaml config --quiet
docker compose --env-file .env -f infra/compose.yaml up --build -d
```

This variant requires an existing `.env`. Do not commit secrets; Compose defaults are for local development only. Bind addresses, host ports, `APP_ENV`, `JWT_SECRET`, `ENABLED_MODULES`, and `GUEST_ENABLED_MODULES` are configurable. Enabled modules are not necessarily implemented modules.

### Service health configuration

Gateway health checks use `IDENTITY_SERVICE_ADDRESS`, `FARM_SERVICE_ADDRESS`, `CATALOG_SERVICE_ADDRESS`, `PLANNING_SERVICE_ADDRESS`, `ANALYSIS_SERVICE_ADDRESS`, and `MEDIA_SERVICE_ADDRESS`, defaulting to their Compose service names on port `50051`. All six services are checked regardless of module flags. Rebuild Gateway, Identity, Farm and Catalog together for the additive `farmplan.health.v1.DiagnosticsService` contract and shared health package. An older service without diagnostics reports `diagnostics_unsupported` and cannot falsely report ready; placeholders intentionally retain their existing standard health protocol. The gateway Compose probe allows five seconds for the aggregated response; a failed downstream service also marks the gateway container unhealthy. PostgreSQL, Redis, migration tasks, and the unimplemented background worker are not included as separate microservices; PostgreSQL is probed through each owning service. Each database/schema check has a 300 ms whole-check budget, including pool acquisition, and reads no domain records. Farm JSON development mode reports `storageBackend: json`, `persistent: false` and a skipped schema check, not a fictional healthy database. Schema failures require checking service migrations; database failures/timeouts require checking connectivity, pool pressure and database load. Do not delete database volumes to resolve missing migrations.

### Docker migration discovery

Both Compose migration tasks mount their complete service-owned migration directories and run `scripts/run_sql_migrations.sh`. All `*.sql` files run in filename order, including Identity `001_create_users.sql` and `002_identity_sessions.sql`, and Farm `001_create_farms.sql` and `002_create_fields.sql`. Services wait for their migration task to complete successfully. The runner stops on errors and wraps each service's migration set in one transaction.

Migrations run against existing PostgreSQL volumes too; do not delete volumes to apply these changes. To explicitly rerun migrations on an existing stack before restarting the updated services:

```sh
docker compose -f infra/compose.yaml run --rm identity-migrations
docker compose -f infra/compose.yaml run --rm farm-migrations
docker compose -f infra/compose.yaml up --build -d
```

There is no migration ledger: current migrations are repeatable, and future SQL files must remain repeatable and transaction-compatible until a version-tracking runner is introduced. SQL-double tests and Compose configuration validation do not establish live database upgrade or rollback behavior.

### Catalog Service

The Catalog Service has its own database (`farmplan_catalog`) created by `catalog-db-init`, migrations in `catalog-migrations`, a gRPC server, a job worker, and an on-demand admin CLI. Plant datasets are never part of the repository or images: put them under `data/catalog/` (or set `CATALOG_DATASET_DIR`), which is mounted read-only. Register and import them as described in [Catalog operations](catalog/operations.md#importing-a-dataset). The Gateway and Catalog must share `INTERNAL_AUTH_SECRET`. Published catalog data can be read without an account; see [Catalog API](catalog/api.md#authentication-and-authorization).

The Catalog review follow-up adds repeatable migration `003_import_safety.sql`, schema marker `3`, staged imports and enforced redistribution permissions. Apply migrations before updated server/worker images; stop old workers and reconcile unsafe historical in-place imports without deleting volumes. The Gateway's anonymous rate limits are local to each process; the image disables proxy-header rewriting. Read [Catalog operations](catalog/operations.md) and [review follow-up](catalog/review-follow-up.md) before rollout. Current live database tests run against disposable databases, not production data.

### First start, registration, and roles

On a fresh installation the GUI calls `GET /api/v1/setup`. While `setupRequired` is `true`, normal registration is blocked (`409 setup_required`), and `POST /api/v1/setup` creates the first administrator exactly once and logs them in. The request body is `{"email", "password", "displayName", "publicRegistrationEnabled", "setupToken"}`, and a second call returns `409 setup_completed`. Afterwards, users register themselves through `POST /api/v1/auth/register` while public registration is enabled; otherwise they get `403 registration_disabled`. Administrators manage the instance through:

| Route | Purpose |
| --- | --- |
| `GET /api/v1/admin/users?pageSize&pageToken&q&role` | List users (keyset by email) |
| `PUT /api/v1/admin/users/{userId}/role` `{"role": "user" \| "moderator" \| "admin"}` | Change a role; applies immediately because Identity reads roles live |
| `GET` / `PATCH /api/v1/admin/settings` `{"publicRegistrationEnabled": bool}` | Toggle public registration |

The last administrator can be neither demoted nor deleted (`409 last_admin`). Identity enforces all of these rules; the Gateway only forwards the bearer token and the machine-readable reason codes.

`SETUP_TOKEN` protects setup against whoever reaches a fresh instance first. If it is set, `POST /api/v1/setup` requires it, and `GET /api/v1/setup` reports `setupTokenRequired`. In production (`APP_ENV=production`), setup is refused (`409 setup_token_not_configured`) until `SETUP_TOKEN` is configured. Migration `004_instance_settings.sql` marks existing installations that already have an administrator as set up.

The Catalog test suites need a disposable PostgreSQL database via `CATALOG_TEST_DATABASE_URL`; see [Catalog testing](catalog/testing.md).

### Authenticated overview

`GET /api/v1/overview` is a global dashboard endpoint requiring a registered user's bearer access JWT, independent of module enablement. It has its own `overview` OpenAPI group and can be extended with statistics from other domains. It returns `{"farmCount": 2, "fieldCount": 5}` for that user's owned farms and their independent Fields. Empty accounts return zero counts; guests receive `403` and invalid or missing credentials `401`. Disabling the Farm module does not disable this global endpoint. Client-supplied owner IDs cannot change the scope. Embedded legacy Fields are retained but not counted, matching Farm summaries. The dedicated Farm `GetOverview` gRPC operation performs a single owner-scoped aggregate query, not paginated resource listing. This is not the legacy Catalog overview (LEG-05), which remains outstanding.

### Identity wishlist migration and validation

Apply `services/identity-service/migrations/002_identity_sessions.sql` before starting the updated Identity service; use the existing migration task, which processes SQL files in filename order. It adds user credential versions/timestamps and hashed refresh sessions. No live migration was executed during this increment.

On November 8, 2026, `.venv/bin/python -m pytest -q` passed all 82 discovered tests without skips. Gateway tests mock gRPC and Identity tests use a SQL double, so live PostgreSQL migration/rollback/concurrency and gateway-to-service acceptance remain unverified. The run emitted pytest-asyncio, Starlette/AnyIO, and Pydantic alias-schema warnings; registration alias behavior is covered by tests. See the service READMEs for cookie/proxy policy and compatibility changes. Bruno requests were updated but not executed.

### Farm development mock mode

The [Farm service guide](../services/farm-service/README.md) documents `FARM_STORAGE_BACKEND=json` with `APP_ENV=development`. It loads synthetic seed data into memory, resets on restart, and does not bypass owner checks. Identity and existing Compose dependencies still require PostgreSQL. PostgreSQL remains the default Farm backend; no new central database service or background worker is introduced.

Farm increment validation: `.venv/bin/python -m pytest -q` passed 88 tests without skips. Tests include service-level loopback gRPC against JSON state; live PostgreSQL and full deployed-stack acceptance remain unverified. Existing dependency/schema warnings remain.

### Independent Fields

Apply `services/farm-service/migrations/002_create_fields.sql` before starting the PostgreSQL-backed service. It adds an indexed Field table with Farm FK deletion cascade and does not transform embedded legacy Fields. JSON development mode includes an independent synthetic Field. Farm summaries count only independent Fields, not retained embedded records.

Shapely and pyproj are declared service dependencies for topology validation and WGS84 geodesic measurements; the gateway development requirements include the Farm dependencies for in-process tests. Geometry uses GeoJSON longitude/latitude and metres/square metres, with bounded input and no silent repair. See the [service guide](../services/farm-service/README.md) for import formats and explicit global/polar limitations.

`.venv/bin/python -m pytest -q` passed all 128 tests without skips. Coverage includes Field ownership, geometry failures, bulk/PATCH rollback, loopback gRPC, and SQL transaction-double orchestration. Live PostgreSQL migration/FK/locking behavior, deployed-stack acceptance, and Bruno execution remain unverified; Docker daemon access was denied during the integration probe.

### Weather archive (Farm outbox → Analysis)

Compose adds `analysis-db-init`, `analysis-migrations`, `analysis-service`, `analysis-weather-worker` and `farm-outbox-relay`. Rebuild Farm and Analysis together and apply Farm migration `003` before starting the updated Farm service. The worker calls the public Bright Sky API (free, keyless; DWD terms apply). Inspect progress with `SELECT cell_id, status, fetched_through, last_error FROM weather_cell;` in `farmplan_analysis` and `SELECT status, last_error, count(*) FROM farm_outbox GROUP BY 1, 2;` in the Farm database. Details: [Analysis Service](../services/analysis-service/README.md).

Field hardiness zones use the same relay and the coords.zone API. That API is free and needs no key, but is limited to 100 lookups per month per IP (1,000 with a free `HARDINESS_API_KEY`). Avoid backfilling large datasets in development. Check `SELECT * FROM provider_quota;` and `SELECT status, count(*) FROM hardiness_zone_cell GROUP BY 1;` in `farmplan_analysis`. A live isolated Compose run on December 17, 2026 resolved 3 Fields in 2 cells with 2 provider requests. After this increment, `python -m pytest -q` passed 766 tests with no skips in the CI-equivalent container.

Validation on December 17, 2026 (Python 3.12 container with the CI requirements, disposable PostGIS 16 reached through `CATALOG_TEST_DATABASE_URL`): `python -m pytest -q` passed 751 tests with no skips. An isolated Compose project (`-p fp-weather-e2e`, overridden PostgreSQL port) with the live Bright Sky API stored 203 months for one shared cell after three Farm creations by three users. It made 17 provider requests and removed its volumes afterwards.

### Python tests

```sh
python3 -m pytest
```

Run this from the repository root to discover the full current Python suite, including Identity and Gateway tests. Test initialization may generate Protobuf code under `.generated/`. Development dependencies are described in [Identity requirements-dev](../services/identity-service/requirements-dev.txt) and [Gateway requirements-dev](../services/api-gateway/requirements-dev.txt). The initial `python3 -m pytest` attempt on November 5, 2026 exited 2 during collection because system Python lacked `grpc_tools`. The follow-up used an isolated Python 3.11 environment with the declared development dependencies: `.venv/bin/python -m pytest` passed all 27 discovered tests. This does not establish missing PostgreSQL/gRPC end-to-end or legacy parity coverage.

The environment used here lacks Python 3.11 `ensurepip`; creating `.venv` left an interpreter but could not bootstrap pip. The already available system pip populated that isolated environment with:

```sh
python3 -m pip --python .venv/bin/python install -r services/identity-service/requirements-dev.txt -r services/api-gateway/requirements-dev.txt
.venv/bin/python -m pytest
```

Dependency installation uses PyPI and may access the network. `.venv` and generated Protobuf files are ignored and must not be committed. On a normal environment with `venv` support, prefer creating a complete virtual environment and invoking its own pip. The test run reported deprecation warnings for the unset pytest-asyncio fixture-loop scope and a Starlette/AnyIO alias; these unrelated warnings were not suppressed or fixed.

Farm/Field now have dedicated tests under `services/farm-service/tests`, including loopback gRPC against JSON storage; these do not replace live PostgreSQL integration tests. This invocation cannot establish domain coverage for the health placeholders or the unimplemented worker.

### Continuous integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every push and on pull requests targeting `develop` or `main`. It contains two jobs:

- **Python tests:** installs Python 3.12 (matching the service images) and the Identity/Gateway/Catalog/Analysis development requirements, starts disposable PostGIS 16, sets `CATALOG_TEST_DATABASE_URL`, `FARM_TEST_DATABASE_URL` and `ANALYSIS_TEST_DATABASE_URL`, and runs `python -m pytest -q`.
- **Compose configuration:** runs `docker compose -f infra/compose.yaml config --quiet`.

The updated workflow includes Catalog PostgreSQL and Gateway→Catalog loopback acceptance tests, but has not been executed on GitHub in this review follow-up. It does not start the full Compose stack. Formatting, linting, type checks, Conventional Commit/AI-trailer validation, and branch protection are not yet part of CI.

## Workflows not yet available

Catalog has a job worker and transactionally written outbox rows, but no outbox dispatcher. Farm outbox processing and domain end-to-end invocation for Planning, Analysis and Media remain unavailable. Add commands only after implementation and verification; see the [roadmap](roadmap.md).

## Documentation and parity validation

Follow [CONTRIBUTING.md](../CONTRIBUTING.md): work on feature branches with PRs only to `develop`, never push directly to `develop` or `main`, promote only through a separately reviewed `develop` → `main` PR after the current `develop` revision and promotion checks pass the full suite and integration/acceptance validation, use Conventional Commits, and record exact-model AI attribution in commits, PRs, and [the provenance record](ai-contributions.md). Prefer small intermediate commits. The full repository test suite and all required checks must pass before every commit, push for review, and merge, including prose-only changes. Missing dependencies, unavailable integration infrastructure, failures, or unexecuted checks block readiness; no documentation-only exemption applies.

Maintain all documentation, agent instructions, and skills in clear English. Additionally check local links, skill frontmatter, technical identifiers/paths, current-versus-target distinctions, and `git --no-pager diff --check`. The Python command above covers current discovered tests, not absent domain/integration tests or future non-Python suites. Add their commands when implemented; do not mistake absent coverage for passing parity.

semantic-release, Conventional Commit/AI-trailer CI validation, and branch protection are required targets but are not configured yet. See the contribution guide for release policy and required hosting/CI controls.

Migration completion additionally requires the verified legacy inventory, explicit data/API compatibility decisions, and passing capability-level regression/acceptance tests described in the roadmap. Documentation checks alone do not establish functional parity.
