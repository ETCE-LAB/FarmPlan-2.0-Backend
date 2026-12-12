import asyncio
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import grpc
import pytest
from fastapi.testclient import TestClient
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2

from farmplan_gateway import health_checks
from farmplan_gateway import main as gateway
from farmplan_observability import CheckResult, DiagnosticHealth


def report(**changes):
    fields = dict(
        status="ok", uptime_seconds=12.345, checked_at="2026-12-12T12:00:00+00:00",
        details={"storageBackend": "postgres", "persistent": "true", "private": "private-secret"},
        checks={"database": CheckResult(status="ok", latency_ms=1.234),
                "schema": CheckResult(status="ok", latency_ms=2)},
    )
    fields.update(changes)
    return diagnostics_pb2.HealthReport(**fields)


def test_public_report_only_exposes_safe_fields():
    result = health_checks.public_report(report())
    assert result == {
        "readiness": "ok", "uptimeSeconds": 12.35, "checkedAt": "2026-12-12T12:00:00+00:00",
        "checks": {"database": {"status": "ok", "latencyMs": 1.23},
                   "schema": {"status": "ok", "latencyMs": 2.0}},
        "storageBackend": "postgres", "persistent": True,
    }
    assert "private-secret" not in json.dumps(result)


@pytest.mark.parametrize("changes", [
    {"status": "private-secret"}, {"checks": {}},
    {"uptime_seconds": float("nan")}, {"uptime_seconds": float("inf")}, {"uptime_seconds": -1},
    {"checked_at": "private-secret"}, {"checked_at": "2026-12-12T12:00:00"},
    {"checked_at": "2026-12-12T12:00:00+01:00"},
    {"details": {"storageBackend": "private-secret", "persistent": "true"}},
    {"details": {"storageBackend": "postgres", "persistent": "false"}},
    {"checks": {"database": CheckResult(status="skipped"), "schema": CheckResult(status="ok")}},
    {"checks": {"database": CheckResult(status="error"), "schema": CheckResult(status="ok")}},
    {"checks": {"database": CheckResult(status="ok", latency_ms=float("nan")), "schema": CheckResult(status="ok")}},
    {"checks": {"database": CheckResult(status="ok", latency_ms=-1), "schema": CheckResult(status="ok")}},
])
def test_invalid_reports_fail_closed(changes):
    with pytest.raises(ValueError):
        health_checks.public_report(report(**changes))


def test_error_reason_is_sanitized():
    result = health_checks.public_report(report(status="error", checks={
        "database": CheckResult(status="error", reason="postgresql://private-secret"),
        "schema": CheckResult(status="error", reason="timeout"),
    }))
    assert result["checks"]["database"]["reason"] == "check_failed"
    assert result["checks"]["schema"]["reason"] == "timeout"
    assert "private-secret" not in json.dumps(result)


@pytest.mark.asyncio
@pytest.mark.parametrize("domain", ["identity", "farm", "catalog"])
@pytest.mark.parametrize("failed", [False, True])
async def test_live_process_with_failed_dependency_is_not_healthy(monkeypatch, domain, failed):
    async def database():
        if failed:
            raise OSError("postgresql://private-secret")
        return CheckResult(status="ok")

    async def schema():
        return CheckResult(status="ok")

    server = grpc.aio.server()
    diagnostics = DiagnosticHealth(
        f"farmplan.{domain}.v1.ExampleService", {"database": database, "schema": schema},
        details={"storageBackend": "postgres", "persistent": "true"},
    )
    diagnostics.register(server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        result = await health_checks.check_service_diagnostics(f"127.0.0.1:{port}")
        assert result["liveness"] == "ok"
        assert result["readiness"] == ("error" if failed else "ok")
        assert result["status"] == ("not_serving" if failed else "ok")
        assert result["checks"]["database"]["status"] == ("error" if failed else "ok")
        assert result["latencyMs"] >= 0
        assert result["uptimeSeconds"] >= 0
        assert datetime.fromisoformat(result["checkedAt"]).utcoffset() == timezone.utc.utcoffset(None)
        assert "private-secret" not in json.dumps(result)

        async def service_diagnostics(address):
            return result if address == gateway.HEALTH_SERVICE_ADDRESSES[domain] else {"status": "ok"}

        monkeypatch.setattr(gateway, "check_service_diagnostics", service_diagnostics)
        monkeypatch.setattr(gateway, "check_service_health", AsyncMock(return_value="ok"))
        response = await gateway.health()
        assert response.status_code == (503 if failed else 200)
        assert json.loads(response.body)["details"][domain] == result
    finally:
        await diagnostics.shutdown()
        await server.stop(0)


@pytest.mark.asyncio
async def test_legacy_server_without_diagnostics_is_not_reported_ready():
    server = grpc.aio.server()
    health_pb2_grpc.add_HealthServicer_to_server(health.aio.HealthServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        result = await health_checks.check_service_diagnostics(f"127.0.0.1:{port}")
        assert result["liveness"] == "ok"
        assert result["readiness"] == "unavailable"
        assert result["status"] == "unavailable"
        assert result["reason"] == "diagnostics_unsupported"
    finally:
        await server.stop(0)


@pytest.mark.asyncio
async def test_deadline_and_channel_cleanup(monkeypatch):
    channel = AsyncMock()
    channel.__aenter__.return_value = channel
    monkeypatch.setattr(health_checks.grpc.aio, "insecure_channel", lambda *a, **k: channel)
    started = set()

    async def blocked(name):
        started.add(name)
        await asyncio.Event().wait()

    monkeypatch.setattr(health_checks.health_pb2_grpc, "HealthStub", lambda c: type("Stub", (), {
        "Check": staticmethod(lambda *a, **k: blocked("liveness")),
    })())
    monkeypatch.setattr(health_checks.diagnostics_pb2_grpc, "DiagnosticsServiceStub", lambda c: type("Stub", (), {
        "Check": staticmethod(lambda *a, **k: blocked("readiness")),
    })())
    monkeypatch.setattr(health_checks, "HEALTH_CHECK_TIMEOUT", 0.02)
    result = await asyncio.wait_for(health_checks.check_service_diagnostics("private-secret"), 0.5)
    assert result["status"] == "unavailable"
    assert result["reason"] == "timeout"
    assert started == {"liveness", "readiness"}
    channel.__aexit__.assert_awaited_once()
    assert "private-secret" not in json.dumps(result)


@pytest.mark.asyncio
async def test_farm_json_mode_is_explicitly_ephemeral():
    async def storage():
        return CheckResult(status="ok")

    async def schema():
        return CheckResult(status="skipped")

    server = grpc.aio.server()
    diagnostics = DiagnosticHealth("farmplan.farm.v1.FarmService", {"storage": storage, "schema": schema},
                                   {"storageBackend": "json", "persistent": "false"})
    diagnostics.register(server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    try:
        result = await health_checks.check_service_diagnostics(f"127.0.0.1:{port}")
        assert result["status"] == "ok"
        assert result["storageBackend"] == "json"
        assert result["persistent"] is False
        assert result["checks"]["schema"]["status"] == "skipped"
        assert "database" not in result["checks"]
        await diagnostics.shutdown()
        stopped = await health_checks.check_service_diagnostics(f"127.0.0.1:{port}")
        assert stopped["status"] == "not_serving"
        assert stopped["liveness"] == "not_serving"
        assert stopped["readiness"] == "error"
    finally:
        await server.stop(0)
