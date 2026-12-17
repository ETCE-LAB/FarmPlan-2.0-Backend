"""Domain errors mapped to standard gRPC status codes by the service layer."""
from __future__ import annotations

import grpc


class CatalogError(Exception):
    status = grpc.StatusCode.INTERNAL
    reason = "internal"

    def __init__(self, message: str = "", reason: str | None = None, path: str | None = None):
        super().__init__(message)
        self.message = message
        if reason:
            self.reason = reason
        self.path = path


class InvalidArgument(CatalogError):
    status = grpc.StatusCode.INVALID_ARGUMENT
    reason = "invalid_argument"

    def __init__(self, path: str, reason: str = "invalid_value", message: str = "Invalid request value."):
        super().__init__(message, reason, path)


class NotFound(CatalogError):
    status = grpc.StatusCode.NOT_FOUND
    reason = "not_found"


class AlreadyExists(CatalogError):
    status = grpc.StatusCode.ALREADY_EXISTS
    reason = "already_exists"


class FailedPrecondition(CatalogError):
    status = grpc.StatusCode.FAILED_PRECONDITION
    reason = "failed_precondition"


class Aborted(CatalogError):
    status = grpc.StatusCode.ABORTED
    reason = "revision_mismatch"


class PermissionDeniedError(CatalogError):
    status = grpc.StatusCode.PERMISSION_DENIED
    reason = "permission_denied"


class UnauthenticatedError(CatalogError):
    status = grpc.StatusCode.UNAUTHENTICATED
    reason = "unauthenticated"


class ResourceExhausted(CatalogError):
    status = grpc.StatusCode.RESOURCE_EXHAUSTED
    reason = "resource_exhausted"
