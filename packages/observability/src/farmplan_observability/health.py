"""Bounded diagnostics, separate process liveness, and terminal shutdown."""

import asyncio
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

import grpc
from grpc_health.v1 import health, health_pb2, health_pb2_grpc
from health.v1 import health_pb2 as diagnostics_pb2
from health.v1 import health_pb2_grpc as diagnostics_pb2_grpc

CHECK_TIMEOUT = 0.3
WATCH_POLL_INTERVAL = 5.0
Check = Callable[[], Awaitable[diagnostics_pb2.CheckResult]]


class _ReadinessHealth(health.aio.HealthServicer):
    def __init__(self, diagnostics: "DiagnosticHealth") -> None:
        super().__init__()
        self._diagnostics = diagnostics
        self._watch_lock = asyncio.Lock()
        self._readiness_watchers = 0
        self._polling_task: asyncio.Task | None = None
        # Registration is synchronous: the known readiness name starts not ready
        # until a diagnostic report has completed. The base keeps '' serving.
        self._server_status[diagnostics.service_name] = health_pb2.HealthCheckResponse.NOT_SERVING

    async def Check(self, request, context):
        if request.service == self._diagnostics.service_name:
            await self._diagnostics.report()
        return await super().Check(request, context)

    async def _poll_readiness(self) -> None:
        while not self._diagnostics._shutdown:
            await asyncio.sleep(WATCH_POLL_INTERVAL)
            if not self._diagnostics._shutdown:
                await self._diagnostics.report()

    async def _stop_polling(self) -> None:
        # The watch lock serializes reaping with new watchers and shutdown.
        if self._polling_task is not None:
            self._polling_task.cancel()
            await asyncio.gather(self._polling_task, return_exceptions=True)
            self._polling_task = None

    async def stop_polling(self) -> None:
        async with self._watch_lock:
            await self._stop_polling()

    async def Watch(self, request, context):
        if request.service != self._diagnostics.service_name:
            await super().Watch(request, context)
            return

        await self._diagnostics.report()
        async with self._watch_lock:
            self._readiness_watchers += 1
            if not self._diagnostics._shutdown and self._polling_task is None:
                self._polling_task = asyncio.create_task(self._poll_readiness())
            condition = self._server_watchers[request.service]
        try:
            # Keep the shared notification condition until the last named watcher
            # leaves; removing it on any disconnect would orphan other streams.
            async with condition:
                last_status = None
                while True:
                    status = self._server_status[request.service]
                    if status != last_status:
                        await context.write(health_pb2.HealthCheckResponse(status=status))
                    last_status = status
                    await condition.wait()
        finally:
            async with self._watch_lock:
                self._readiness_watchers -= 1
                if not self._readiness_watchers:
                    self._server_watchers.pop(request.service, None)
                    await self._stop_polling()


class DiagnosticHealth(diagnostics_pb2_grpc.DiagnosticsServiceServicer):
    """Run service-owned async checks; no dependency clients or database logic.

    Checks must be cancellation-cooperative and include resource acquisition and
    the probe itself inside the callable. Details and check names must be fixed,
    safe operational metadata: they are copied verbatim into reports.
    """

    def __init__(
        self,
        service_name: str,
        checks: dict[str, Check],
        details: dict[str, str] | None = None,
    ) -> None:
        if not service_name:
            raise ValueError("service_name must not be empty (reserved for liveness)")
        self.service_name = service_name
        self._checks = dict(checks)
        self._details = dict(details or {})
        self._started_at = time.monotonic()
        self._shutdown = False
        self._state_lock = asyncio.Lock()
        self._health = _ReadinessHealth(self)

    def register(self, server: grpc.aio.Server) -> None:
        """Synchronously register diagnostics and standard gRPC Health once."""
        diagnostics_pb2_grpc.add_DiagnosticsServiceServicer_to_server(self, server)
        health_pb2_grpc.add_HealthServicer_to_server(self._health, server)

    async def _run_check(self, check: Check) -> diagnostics_pb2.CheckResult:
        started_at = time.monotonic()
        try:
            result = await asyncio.wait_for(check(), timeout=CHECK_TIMEOUT)
            if not isinstance(result, diagnostics_pb2.CheckResult):
                raise TypeError("Invalid diagnostic check result")
            status = result.status
            if status not in {"ok", "error", "skipped"}:
                status = "error"
            # Never forward arbitrary strings from a check, even on success.
            reason = ""
            if status == "error":
                reason = "timeout" if result.reason == "timeout" else "check_failed"
        except TimeoutError:
            status, reason = "error", "timeout"
        except Exception:
            status, reason = "error", "check_failed"
        # CancelledError is deliberately not caught, including caller cancellation.
        return diagnostics_pb2.CheckResult(
            status=status,
            latency_ms=max(0.0, (time.monotonic() - started_at) * 1000),
            reason=reason,
        )

    async def report(self) -> diagnostics_pb2.HealthReport:
        """Collect fresh checks concurrently and publish the resulting readiness."""
        tasks = [asyncio.create_task(self._run_check(check)) for check in self._checks.values()]
        try:
            results = await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            # A check may itself cancel. gather propagates that cancellation but
            # does not cancel its siblings unless we explicitly clean them up.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        async with self._state_lock:
            ready = (
                not self._shutdown
                and bool(results)
                and all(result.status in {"ok", "skipped"} for result in results)
            )
            await self._health.set(
                self.service_name,
                health_pb2.HealthCheckResponse.SERVING
                if ready else health_pb2.HealthCheckResponse.NOT_SERVING,
            )
            return diagnostics_pb2.HealthReport(
                status="ok" if ready else "error",
                uptime_seconds=max(0.0, time.monotonic() - self._started_at),
                checked_at=datetime.now(timezone.utc).isoformat(),
                checks=dict(zip(self._checks, results)),
                details=self._details,
            )

    async def Check(self, request, context):
        return await self.report()

    async def shutdown(self) -> None:
        """Permanently mark both liveness and readiness NOT_SERVING."""
        # Serialize publication with shutdown so in-flight reports cannot revive
        # readiness, including while Watch notifications yield to the event loop.
        async with self._state_lock:
            self._shutdown = True
            await self._health.enter_graceful_shutdown()
        # A polling report may be waiting for the state lock during cancellation.
        await self._health.stop_polling()
