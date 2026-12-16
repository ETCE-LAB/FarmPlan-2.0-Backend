# Shared health diagnostics

This package provides reusable async gRPC diagnostics, adopted by Identity, Farm,
and Catalog and consumed by the Gateway's public `/health` endpoint. Planning,
Analysis and Media retain their existing process-only standard gRPC health checks. It adds no dependency clients, database queries, telemetry
exporters, or runtime dependencies beyond the services' existing gRPC packages.

## Python API

```python
from farmplan_observability import CHECK_TIMEOUT, CheckResult, DiagnosticHealth, HealthReport

async def dependency_check() -> CheckResult:
    # The owning service includes pool acquisition and its query in this callable.
    return CheckResult(status="ok")

diagnostics = DiagnosticHealth(
    service_name="farmplan.example.v1.ExampleService",
    checks={"dependency": dependency_check},
    details={"mode": "example"},
)
diagnostics.register(server)  # Synchronous, before starting the grpc.aio server.
report: HealthReport = await diagnostics.report()
await diagnostics.shutdown()  # Async, terminal, and idempotent.
```

- Constructor: `DiagnosticHealth(service_name: str, checks: dict[str, Callable[[], Awaitable[CheckResult]]], details: dict[str, str] | None = None)`.
- `register(server: grpc.aio.Server) -> None` registers both
  `farmplan.health.v1.DiagnosticsService` and standard `grpc.health.v1.Health`.
  Register once; do not also register a separate standard health servicer.
- `report() -> HealthReport` and Diagnostics `Check(HealthRequest)` collect fresh
  checks concurrently, with `CHECK_TIMEOUT = 0.3` seconds per entire callable.
  Checks must use non-blocking, cancellation-cooperative I/O and release resources
  on cancellation. As with other asyncio timeouts, blocking code or a coroutine
  suppressing cancellation cannot be forcibly terminated by this helper.
- The helper measures `latency_ms` itself. It emits only `ok`, `error`, or `skipped`
  check states. Success/skipped reasons are empty; failed checks emit
  `check_failed` (including invalid results) or `timeout`. Returned arbitrary
  reasons and raw exceptions are never forwarded or logged. A returned error
  with reason `timeout` preserves that safe code. Cancellation propagates and
  cancels sibling checks rather than returning an error report.
- Report status is `ok` only with at least one check and all checks `ok` or
  `skipped`, unless shutdown has started. Empty checks and shutdown yield `error`.
- Uptime uses a monotonic clock. `checked_at` is an ISO 8601 UTC timestamp;
  Protobuf JSON names it `checkedAt` (alongside `uptimeSeconds` and `latencyMs`).
- Check names and `details` are service-owned, fixed operational metadata, copied
  verbatim. Never supply secrets, connection strings, user data, or raw payloads.
- Standard `Check(service='')` is dependency-independent process liveness and
  stays `SERVING` until shutdown. `Check(service=service_name)` runs diagnostics
  for readiness. Unknown names return `NOT_FOUND`. An empty `service_name` is
  rejected because it is reserved for liveness.
- Standard named readiness `Watch` runs an initial report, then shares one
  polling task across active named readiness streams. The task waits five seconds
  between reports (`WATCH_POLL_INTERVAL` in `farmplan_observability/health.py`,
  monkeypatchable in tests), so dependency failures and recovery publish updates
  without separate unary probes. Each report retains the bounded concurrent checks.
  The last stream's cancellation/disconnect cancels and reaps the polling task;
  there is no periodic work without active named readiness watchers. Empty-name
  liveness and unknown-name streams keep the upstream behavior and never start
  polling; unknown names initially emit `SERVICE_UNKNOWN`.
- `shutdown()` permanently sets both known standard-health names `NOT_SERVING`
  and cancels and reaps polling, even while watchers remain connected. Subsequent
  watchers cannot restart polling. Subsequent or in-flight reports cannot revive
  readiness; report checks can still describe successful dependencies while
  overall status remains `error`.

## Generation, imports, and tests

From the repository root, using the existing service development dependencies:

```sh
python scripts/generate_protos.py
PYTHONPATH=.generated:packages/observability/src python -c 'from farmplan_observability import DiagnosticHealth'
python -m pytest -q packages/observability/tests
```

The generator supports `--output`, `--proto-root`, and optional contract paths
relative to the proto root (for example `health/v1/health.proto`). Generated files
remain under ignored `.generated/`, not in source control. The four implemented
service Dockerfiles generate the health contract and copy the shared package into
their existing `/app/src` Python path. Their test `conftest.py` files provide the
same generated-contract and shared-source imports for standalone execution.

Tests exercise the exact schema, generator/imports, real loopback gRPC,
liveness/readiness separation, empty/skipped checks, concurrency, timeouts during
pool acquisition and queries, sanitized failures, cancellation, standard Watch
failure/recovery without unary probes, shared watcher polling, last-watcher and
in-flight cancellation/deadline cleanup, no polling for liveness/unknown names,
monotonic uptime, UTC timestamps, and terminal shutdown races. These tests do not
prove database readiness, gateway adoption, deployed acceptance, or legacy parity.
