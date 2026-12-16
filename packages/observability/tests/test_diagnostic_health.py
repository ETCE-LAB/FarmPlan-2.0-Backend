import asyncio
import importlib
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import grpc
import pytest
from google.protobuf.descriptor import FieldDescriptor
from grpc_health.v1 import health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2
from health.v1 import health_pb2_grpc as diagnostics_pb2_grpc

from farmplan_observability import CHECK_TIMEOUT, CheckResult, DiagnosticHealth, HealthReport

SERVICE = "farmplan.example.v1.ExampleService"
SERVING = health_pb2.HealthCheckResponse.SERVING
NOT_SERVING = health_pb2.HealthCheckResponse.NOT_SERVING
ROOT = Path(__file__).resolve().parents[3]


async def ok():
    return CheckResult(status="ok")


async def wait_for_watch_cleanup(diagnostics, watchers=0):
    async with asyncio.timeout(1):
        while (
            diagnostics._health._readiness_watchers != watchers
            or (not watchers and diagnostics._health._polling_task is not None)
        ):
            await asyncio.sleep(0.001)


@asynccontextmanager
async def loopback(diagnostics):
    server = grpc.aio.server()
    assert diagnostics.register(server) is None
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
            yield (
                diagnostics_pb2_grpc.DiagnosticsServiceStub(channel),
                health_pb2_grpc.HealthStub(channel),
            )
    finally:
        await diagnostics.shutdown()
        await server.stop(0)


def test_exact_proto_contract():
    descriptor = diagnostics_pb2.DESCRIPTOR
    assert descriptor.package == "farmplan.health.v1"
    assert list(descriptor.dependencies) == []
    assert list(diagnostics_pb2.HealthRequest.DESCRIPTOR.fields) == []
    service = descriptor.services_by_name["DiagnosticsService"]
    assert len(service.methods) == 1
    method = service.methods[0]
    assert method.name == "Check"
    assert method.input_type.full_name == "farmplan.health.v1.HealthRequest"
    assert method.output_type.full_name == "farmplan.health.v1.HealthReport"
    assert not method.client_streaming and not method.server_streaming
    assert [(f.name, f.number, f.type) for f in HealthReport.DESCRIPTOR.fields] == [
        ("status", 1, FieldDescriptor.TYPE_STRING),
        ("uptime_seconds", 2, FieldDescriptor.TYPE_DOUBLE),
        ("checked_at", 3, FieldDescriptor.TYPE_STRING),
        ("checks", 4, FieldDescriptor.TYPE_MESSAGE),
        ("details", 5, FieldDescriptor.TYPE_MESSAGE),
    ]
    checks = HealthReport.DESCRIPTOR.fields_by_name["checks"].message_type
    details = HealthReport.DESCRIPTOR.fields_by_name["details"].message_type
    assert checks.GetOptions().map_entry and details.GetOptions().map_entry
    assert checks.fields_by_name["key"].type == FieldDescriptor.TYPE_STRING
    assert checks.fields_by_name["value"].message_type.full_name == "farmplan.health.v1.CheckResult"
    assert details.fields_by_name["key"].type == FieldDescriptor.TYPE_STRING
    assert details.fields_by_name["value"].type == FieldDescriptor.TYPE_STRING
    assert [(f.name, f.number, f.type) for f in CheckResult.DESCRIPTOR.fields] == [
        ("status", 1, FieldDescriptor.TYPE_STRING),
        ("latency_ms", 2, FieldDescriptor.TYPE_DOUBLE),
        ("reason", 3, FieldDescriptor.TYPE_STRING),
    ]
    assert CHECK_TIMEOUT == 0.3
    assert importlib.import_module("farmplan_observability.health").WATCH_POLL_INTERVAL == 5.0


@pytest.mark.parametrize("subset", [False, True])
def test_generator_and_shared_imports(tmp_path, subset):
    command = [sys.executable, str(ROOT / "scripts/generate_protos.py"), "--output", str(tmp_path)]
    if subset:
        command.extend(["--proto-root", str(ROOT / "packages/api-contracts/proto"), "health/v1/health.proto"])
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=15)
    assert (tmp_path / "health/v1/health_pb2_grpc.py").is_file()
    if not subset:
        for domain in ["identity", "farm", "catalog"]:
            assert (tmp_path / domain / "v1" / f"{domain}_pb2_grpc.py").is_file()
    subprocess.run([
        sys.executable, "-c",
        "import sys; sys.path[:0] = sys.argv[1:]; "
        "from farmplan_observability import DiagnosticHealth, CheckResult; "
        "from health.v1.health_pb2_grpc import DiagnosticsServiceStub",
        str(tmp_path), str(ROOT / "packages/observability/src"),
    ], check=True, capture_output=True, text=True, timeout=15)


@pytest.mark.asyncio
async def test_loopback_diagnostics_and_standard_health():
    diagnostics = DiagnosticHealth(SERVICE, {"postgres": ok}, {"mode": "test"})
    async with loopback(diagnostics) as (stub, standard):
        report = await stub.Check(diagnostics_pb2.HealthRequest(), timeout=1)
        assert isinstance(report, HealthReport)
        assert report.status == "ok"
        assert report.checks["postgres"].status == "ok"
        assert report.checks["postgres"].reason == ""
        assert report.checks["postgres"].latency_ms >= 0
        assert report.uptime_seconds >= 0
        assert datetime.fromisoformat(report.checked_at).utcoffset() == timedelta(0)
        assert dict(report.details) == {"mode": "test"}
        assert (await standard.Check(health_pb2.HealthCheckRequest(), timeout=1)).status == SERVING
        assert (await standard.Check(health_pb2.HealthCheckRequest(service=SERVICE), timeout=1)).status == SERVING
        with pytest.raises(grpc.aio.AioRpcError) as error:
            await standard.Check(health_pb2.HealthCheckRequest(service="unknown"), timeout=1)
        assert error.value.code() == grpc.StatusCode.NOT_FOUND


@pytest.mark.asyncio
@pytest.mark.parametrize("statuses,expected", [([], "error"), (["skipped"], "ok"), (["ok", "skipped"], "ok"), (["error", "skipped"], "error")])
async def test_readiness_requires_nonempty_successful_or_skipped_checks(statuses, expected):
    def make_check(status):
        async def check():
            return CheckResult(status=status)
        return check

    diagnostics = DiagnosticHealth(SERVICE, {str(i): make_check(s) for i, s in enumerate(statuses)})
    async with loopback(diagnostics) as (stub, standard):
        assert (await stub.Check(diagnostics_pb2.HealthRequest(), timeout=1)).status == expected
        assert (await standard.Check(health_pb2.HealthCheckRequest(), timeout=1)).status == SERVING
        ready = await standard.Check(health_pb2.HealthCheckRequest(service=SERVICE), timeout=1)
        assert ready.status == (SERVING if expected == "ok" else NOT_SERVING)


@pytest.mark.asyncio
async def test_checks_run_concurrently():
    started = [asyncio.Event() for _ in range(4)]
    release = asyncio.Event()

    def make_check(event):
        async def check():
            event.set()
            await release.wait()
            return CheckResult(status="ok")
        return check

    diagnostics = DiagnosticHealth(SERVICE, {str(i): make_check(e) for i, e in enumerate(started)})
    task = asyncio.create_task(diagnostics.report())
    try:
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started)), timeout=0.2)
        release.set()
        assert (await task).status == "ok"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_timeout_bounds_acquisition_and_query_and_cleans_up():
    pool = asyncio.Semaphore(0)
    query_finished = asyncio.Event()
    acquire_finished = asyncio.Event()

    async def acquire():
        try:
            async with pool:
                return CheckResult(status="ok")
        finally:
            acquire_finished.set()

    async def query():
        try:
            await asyncio.Event().wait()
        finally:
            query_finished.set()

    diagnostics = DiagnosticHealth(SERVICE, {"pool_acquisition": acquire, "query": query, "other": ok})
    async with loopback(diagnostics) as (stub, standard):
        start = asyncio.get_running_loop().time()
        report = await stub.Check(diagnostics_pb2.HealthRequest(), timeout=1)
        elapsed = asyncio.get_running_loop().time() - start
        assert CHECK_TIMEOUT <= elapsed < CHECK_TIMEOUT * 2 + 0.1
        assert report.status == "error"
        for name in ["pool_acquisition", "query"]:
            assert report.checks[name].status == "error"
            assert report.checks[name].reason == "timeout"
            assert report.checks[name].latency_ms >= CHECK_TIMEOUT * 1000
        assert report.checks["other"].status == "ok"
        assert query_finished.is_set() and acquire_finished.is_set()
        assert (await standard.Check(health_pb2.HealthCheckRequest(), timeout=1)).status == SERVING


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["exception", "returned_error", "invalid_status", "invalid_type", "success_reason", "skipped_reason", "safe_timeout"])
async def test_errors_and_returned_reasons_are_sanitized(failure, caplog):
    unsafe = "synthetic-password=never-expose-me"

    async def check():
        if failure == "exception":
            raise RuntimeError(unsafe)
        if failure == "invalid_type":
            return unsafe
        statuses = {"success_reason": "ok", "skipped_reason": "skipped", "invalid_status": unsafe}
        return CheckResult(status=statuses.get(failure, "error"), reason="timeout" if failure == "safe_timeout" else unsafe, latency_ms=-123)

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (stub, _):
        report = await stub.Check(diagnostics_pb2.HealthRequest(), timeout=1)
        result = report.checks["dependency"]
        assert unsafe not in str(report)
        assert unsafe not in caplog.text
        assert result.latency_ms >= 0
        if failure in {"success_reason", "skipped_reason"}:
            assert report.status == "ok"
            assert result.reason == ""
        else:
            assert report.status == "error"
            assert result.status == "error"
            assert result.reason == ("timeout" if failure == "safe_timeout" else "check_failed")


@pytest.mark.asyncio
async def test_report_cancellation_propagates_and_cleans_up_all_checks():
    started = [asyncio.Event(), asyncio.Event()]
    finished = [asyncio.Event(), asyncio.Event()]

    def make_check(index):
        async def check():
            started[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                finished[index].set()
        return check

    diagnostics = DiagnosticHealth(SERVICE, {str(i): make_check(i) for i in range(2)})
    task = asyncio.create_task(diagnostics.report())
    await asyncio.wait_for(asyncio.gather(*(e.wait() for e in started)), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert all(e.is_set() for e in finished)


@pytest.mark.asyncio
async def test_check_cancellation_is_not_converted_to_failure():
    started = asyncio.Event()
    finished = asyncio.Event()

    async def sibling():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async def cancelled():
        await started.wait()
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await DiagnosticHealth(SERVICE, {"cancelled": cancelled, "sibling": sibling}).report()
    assert finished.is_set()


@pytest.mark.asyncio
async def test_grpc_deadline_cancels_check():
    finished = asyncio.Event()

    async def check():
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    async with loopback(DiagnosticHealth(SERVICE, {"dependency": check})) as (stub, _):
        with pytest.raises(grpc.aio.AioRpcError) as error:
            await stub.Check(diagnostics_pb2.HealthRequest(), timeout=0.05)
        assert error.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
        await asyncio.wait_for(finished.wait(), timeout=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["diagnostics", "standard"])
async def test_shutdown_is_terminal_even_for_inflight_reports(transport):
    started = asyncio.Event()
    release = asyncio.Event()

    async def check():
        started.set()
        await release.wait()
        return CheckResult(status="ok")

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (stub, standard):
        pending = (
            stub.Check(diagnostics_pb2.HealthRequest(), timeout=1)
            if transport == "diagnostics"
            else standard.Check(health_pb2.HealthCheckRequest(service=SERVICE), timeout=1)
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        await diagnostics.shutdown()
        assert (await standard.Check(health_pb2.HealthCheckRequest(), timeout=1)).status == NOT_SERVING
        release.set()
        response = await pending
        if transport == "diagnostics":
            assert response.status == "error"
            assert response.checks["dependency"].status == "ok"
        else:
            assert response.status == NOT_SERVING
        for _ in range(2):
            assert (await diagnostics.report()).status == "error"
            assert (await standard.Check(health_pb2.HealthCheckRequest(service=SERVICE), timeout=1)).status == NOT_SERVING
            await diagnostics.shutdown()


@pytest.mark.asyncio
async def test_standard_watch_notifies_readiness_and_terminal_liveness(monkeypatch):
    monkeypatch.setattr("farmplan_observability.health.WATCH_POLL_INTERVAL", 0.01)
    healthy = True

    async def check():
        return CheckResult(status="ok" if healthy else "error")

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (_, standard):
        live = standard.Watch(health_pb2.HealthCheckRequest(), timeout=2)
        ready = standard.Watch(health_pb2.HealthCheckRequest(service=SERVICE), timeout=2)
        unknown = standard.Watch(health_pb2.HealthCheckRequest(service="unknown"), timeout=2)
        try:
            assert (await live.read()).status == SERVING
            assert (await ready.read()).status == SERVING
            assert (await unknown.read()).status == health_pb2.HealthCheckResponse.SERVICE_UNKNOWN
            healthy = False
            assert (await ready.read()).status == NOT_SERVING
            healthy = True
            assert (await ready.read()).status == SERVING
            await diagnostics.shutdown()
            assert (await ready.read()).status == NOT_SERVING
            assert (await live.read()).status == NOT_SERVING
        finally:
            live.cancel()
            ready.cancel()
            unknown.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("service", ["", "unknown"])
async def test_liveness_and_unknown_watch_never_start_readiness_polling(monkeypatch, service):
    monkeypatch.setattr("farmplan_observability.health.WATCH_POLL_INTERVAL", 0.01)
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        return CheckResult(status="ok")

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (_, standard):
        await asyncio.sleep(0.03)
        assert calls == 0 and diagnostics._health._polling_task is None
        watch = standard.Watch(health_pb2.HealthCheckRequest(service=service), timeout=1)
        try:
            expected = SERVING if not service else health_pb2.HealthCheckResponse.SERVICE_UNKNOWN
            assert (await watch.read()).status == expected
            await asyncio.sleep(0.03)
            assert calls == 0
            assert diagnostics._health._readiness_watchers == 0
            assert diagnostics._health._polling_task is None
        finally:
            watch.cancel()


@pytest.mark.asyncio
async def test_named_watchers_share_polling_until_last_disconnect(monkeypatch):
    monkeypatch.setattr("farmplan_observability.health.WATCH_POLL_INTERVAL", 0.01)
    healthy = True
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        return CheckResult(status="ok" if healthy else "error")

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (_, standard):
        request = health_pb2.HealthCheckRequest(service=SERVICE)
        first = standard.Watch(request, timeout=2)
        second = standard.Watch(request, timeout=2)
        try:
            assert (await first.read()).status == SERVING
            polling = diagnostics._health._polling_task
            assert polling is not None and not polling.done()
            assert (await second.read()).status == SERVING
            assert diagnostics._health._readiness_watchers == 2
            assert diagnostics._health._polling_task is polling
            first.cancel()
            await wait_for_watch_cleanup(diagnostics, watchers=1)
            assert diagnostics._health._polling_task is polling and not polling.done()
            healthy = False
            assert (await second.read()).status == NOT_SERVING
            healthy = True
            assert (await second.read()).status == SERVING
            second.cancel()
            await wait_for_watch_cleanup(diagnostics)
            assert polling.done()
            stopped_calls = calls
            await asyncio.sleep(0.03)
            assert calls == stopped_calls

            # A later watcher starts a new poller, rather than reusing a reaped task.
            restarted = standard.Watch(request, timeout=1)
            try:
                assert (await restarted.read()).status == SERVING
                assert diagnostics._health._polling_task is not polling
                healthy = False
                assert (await restarted.read()).status == NOT_SERVING
            finally:
                restarted.cancel()
            await wait_for_watch_cleanup(diagnostics)
        finally:
            first.cancel()
            second.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "deadline", "shutdown"])
async def test_watch_stop_cancels_and_reaps_inflight_poll(monkeypatch, stop):
    monkeypatch.setattr("farmplan_observability.health.WATCH_POLL_INTERVAL", 0.01)
    started = asyncio.Event()
    finished = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        if calls > 1:
            started.set()
            try:
                await release.wait()
            finally:
                finished.set()
        return CheckResult(status="ok")

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (_, standard):
        request = health_pb2.HealthCheckRequest(service=SERVICE)
        watch = standard.Watch(request, timeout=0.15 if stop == "deadline" else 2)
        try:
            assert (await watch.read()).status == SERVING
            await asyncio.wait_for(started.wait(), 1)
            polling = diagnostics._health._polling_task
            if stop == "shutdown":
                await diagnostics.shutdown()
                assert (await watch.read()).status == NOT_SERVING
                assert diagnostics._health._polling_task is None
            else:
                if stop == "cancel":
                    watch.cancel()
                else:
                    with pytest.raises(grpc.aio.AioRpcError) as error:
                        await watch.read()
                    assert error.value.code() == grpc.StatusCode.DEADLINE_EXCEEDED
                await wait_for_watch_cleanup(diagnostics)
            assert polling.done() and finished.is_set()
            stopped_calls = calls
            release.set()
            await asyncio.sleep(0.03)
            assert calls == stopped_calls
            if stop == "shutdown":
                # Even a new watcher and a successful initial report cannot revive
                # readiness or restart periodic work after terminal shutdown.
                after_shutdown = standard.Watch(request, timeout=1)
                try:
                    assert (await after_shutdown.read()).status == NOT_SERVING
                    assert diagnostics._health._polling_task is None
                    assert calls == stopped_calls + 1
                    await asyncio.sleep(0.03)
                    assert calls == stopped_calls + 1
                finally:
                    after_shutdown.cancel()
        finally:
            watch.cancel()
        await wait_for_watch_cleanup(diagnostics)


@pytest.mark.asyncio
async def test_watch_cancelled_during_initial_report_does_not_start_polling(monkeypatch):
    monkeypatch.setattr("farmplan_observability.health.WATCH_POLL_INTERVAL", 0.01)
    started = asyncio.Event()
    finished = asyncio.Event()

    async def check():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    diagnostics = DiagnosticHealth(SERVICE, {"dependency": check})
    async with loopback(diagnostics) as (_, standard):
        watch = standard.Watch(health_pb2.HealthCheckRequest(service=SERVICE), timeout=1)
        try:
            await asyncio.wait_for(started.wait(), 1)
            watch.cancel()
            await asyncio.wait_for(finished.wait(), 1)
            await wait_for_watch_cleanup(diagnostics)
            assert diagnostics._health._polling_task is None
        finally:
            watch.cancel()


@pytest.mark.asyncio
async def test_monotonic_uptime_and_copied_configuration(monkeypatch):
    module = importlib.import_module("farmplan_observability.health")
    clock = SimpleNamespace(value=100.0)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.value))
    checks = {"dependency": ok}
    details = {"mode": "test"}
    diagnostics = DiagnosticHealth(SERVICE, checks, details)
    checks.clear()
    details["mode"] = "changed"
    clock.value += 7
    report = await diagnostics.report()
    assert report.uptime_seconds == 7
    assert report.status == "ok"
    assert dict(report.details) == {"mode": "test"}
    assert datetime.fromisoformat(report.checked_at).utcoffset() == timedelta(0)
    report.details["mode"] = "mutated"
    assert (await diagnostics.report()).details["mode"] == "test"


def test_empty_service_name_cannot_override_liveness():
    with pytest.raises(ValueError, match="reserved for liveness"):
        DiagnosticHealth("", {"dependency": ok})
