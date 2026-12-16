"""Read service-owned diagnostics without exposing internal transport details."""

import asyncio
import math
import time
from datetime import datetime, timezone

import grpc
from grpc_health.v1 import health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2
from health.v1 import health_pb2_grpc as diagnostics_pb2_grpc

HEALTH_CHECK_TIMEOUT = 1.0


def public_report(report) -> dict:
    """Allow only the documented operational fields on the public endpoint."""
    backend = report.details.get("storageBackend")
    persistent = report.details.get("persistent")
    if (backend, persistent) not in {("postgres", "true"), ("json", "false")}:
        raise ValueError("Invalid storage diagnostics")
    expected = {"database", "schema"} if backend == "postgres" else {"storage", "schema"}
    if set(report.checks) != expected or report.status not in {"ok", "error"}:
        raise ValueError("Invalid readiness diagnostics")
    if not math.isfinite(report.uptime_seconds) or report.uptime_seconds < 0:
        raise ValueError("Invalid uptime")
    checked_at = datetime.fromisoformat(report.checked_at)
    if checked_at.tzinfo is None or checked_at.utcoffset().total_seconds() != 0:
        raise ValueError("Invalid check timestamp")
    checks = {}
    for name in sorted(expected):
        check = report.checks[name]
        allowed = {"ok", "error", "skipped"} if backend == "json" and name == "schema" else {"ok", "error"}
        if check.status not in allowed or not math.isfinite(check.latency_ms) or check.latency_ms < 0:
            raise ValueError("Invalid component diagnostics")
        checks[name] = {"status": check.status, "latencyMs": round(check.latency_ms, 2)}
        if check.status == "error":
            checks[name]["reason"] = "timeout" if check.reason == "timeout" else "check_failed"
    if report.status == "ok" and any(check["status"] == "error" for check in checks.values()):
        raise ValueError("Inconsistent readiness diagnostics")
    return {
        "readiness": report.status,
        "uptimeSeconds": round(report.uptime_seconds, 2),
        "checkedAt": checked_at.astimezone(timezone.utc).isoformat(),
        "checks": checks,
        "storageBackend": backend,
        "persistent": persistent == "true",
    }


def failure_reason(error) -> str:
    if isinstance(error, TimeoutError):
        return "timeout"
    if isinstance(error, grpc.RpcError):
        if error.code() == grpc.StatusCode.UNIMPLEMENTED:
            return "diagnostics_unsupported"
        if error.code() == grpc.StatusCode.DEADLINE_EXCEEDED:
            return "timeout"
    return "unavailable"


async def check_service_diagnostics(address: str) -> dict:
    started = time.monotonic()
    result = {"status": "unavailable", "liveness": "unavailable", "readiness": "unavailable"}
    try:
        # One deadline bounds DNS, channel setup and both concurrent RPCs.
        async with asyncio.timeout(HEALTH_CHECK_TIMEOUT):
            async with grpc.aio.insecure_channel(address, options=[
                ("grpc.max_receive_message_length", 64 * 1024),
            ]) as channel:
                live, report = await asyncio.gather(
                    health_pb2_grpc.HealthStub(channel).Check(
                        health_pb2.HealthCheckRequest(service=""), timeout=HEALTH_CHECK_TIMEOUT,
                    ),
                    diagnostics_pb2_grpc.DiagnosticsServiceStub(channel).Check(
                        diagnostics_pb2.HealthRequest(), timeout=HEALTH_CHECK_TIMEOUT,
                    ),
                    return_exceptions=True,
                )
                for value in (live, report):
                    if isinstance(value, asyncio.CancelledError):
                        raise value
                if not isinstance(live, Exception):
                    result["liveness"] = "ok" if live.status == health_pb2.HealthCheckResponse.SERVING else "not_serving"
                if isinstance(report, Exception):
                    result["reason"] = failure_reason(report)
                else:
                    try:
                        result.update(public_report(report))
                    except (ValueError, TypeError, AttributeError, OverflowError):
                        result["reason"] = "invalid_response"
                if result["liveness"] == "unavailable" or result["readiness"] == "unavailable":
                    result.setdefault("reason", "unavailable")
                else:
                    result["status"] = "ok" if result["liveness"] == "ok" and result["readiness"] == "ok" else "not_serving"
    except Exception as error:
        result["reason"] = failure_reason(error)
    result["latencyMs"] = round(max(0.0, time.monotonic() - started) * 1000, 2)
    return result
