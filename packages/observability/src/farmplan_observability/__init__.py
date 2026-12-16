"""Shared, dependency-neutral diagnostics for FarmPlan async gRPC services."""

from health.v1.health_pb2 import CheckResult, HealthReport

from .health import CHECK_TIMEOUT, DiagnosticHealth

__all__ = ["CHECK_TIMEOUT", "CheckResult", "DiagnosticHealth", "HealthReport"]
