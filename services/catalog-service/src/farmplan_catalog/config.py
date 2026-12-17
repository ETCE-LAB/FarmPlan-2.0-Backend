"""Environment-based configuration (Twelve-Factor III). Validated once at startup."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

DEVELOPMENT_SECRETS = {
    "local-development-only-internal-auth-secret-change-me",
    "local-development-only-page-token-secret-change-me",
}
DEVELOPMENT_DB_PASSWORDS = {"farmplan-dev-only", "catalog-dev-only"}


class ConfigError(RuntimeError):
    pass


def _int(env, name, default, minimum, maximum):
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


def _float(env, name, default, minimum, maximum):
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = float(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a number") from None
    if not minimum <= value <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}")
    return value


@dataclass(frozen=True)
class Settings:
    app_env: str
    database_url: str
    internal_auth_secret: bytes
    page_token_secret: bytes
    grpc_port: int = 50051
    metrics_port: int = 9102
    db_pool_min: int = 1
    db_pool_max: int = 10
    statement_timeout_ms: int = 10000
    default_page_size: int = 50
    max_page_size: int = 200
    max_batch_ids: int = 500
    planning_batch_size: int = 1000
    max_planning_batch_size: int = 5000
    page_token_ttl_seconds: int = 86400
    max_receive_message_bytes: int = 4 * 1024 * 1024
    max_send_message_bytes: int = 32 * 1024 * 1024
    max_concurrent_rpcs: int = 200
    default_deadline_seconds: float = 30.0
    shutdown_grace_seconds: float = 15.0
    readiness_interval_seconds: float = 5.0
    dataset_root: Path = Path("/datasets")
    # Writable, service-owned area for files uploaded through UploadDatasetFile. Registered
    # paths starting with `uploads/` resolve here; None disables uploads.
    upload_root: Path | None = None
    upload_max_bytes: int = 2 * 1024 ** 3
    upload_timeout_seconds: float = 3600.0
    upload_max_concurrent: int = 2
    import_batch_size: int = 500
    import_max_failure_ratio: float = 0.05
    worker_poll_seconds: float = 5.0
    job_lease_seconds: int = 300
    job_max_attempts: int = 3
    version_retention_count: int = 10
    log_level: str = "INFO"
    service_name: str = "catalog-service"

    @classmethod
    def from_env(cls, env=None, require_secrets: bool = True) -> "Settings":
        env = os.environ if env is None else env
        app_env = env.get("APP_ENV", "development").strip().lower()
        if app_env not in {"development", "test", "production"}:
            raise ConfigError("APP_ENV must be development, test, or production")
        database_url = env.get("CATALOG_DATABASE_URL", "")
        if not database_url:
            raise ConfigError("CATALOG_DATABASE_URL is required")
        internal = env.get("INTERNAL_AUTH_SECRET", "")
        page = env.get("CATALOG_PAGE_TOKEN_SECRET", "")
        if require_secrets:
            for name, value in (("INTERNAL_AUTH_SECRET", internal), ("CATALOG_PAGE_TOKEN_SECRET", page)):
                if len(value.encode("utf-8")) < 32:
                    raise ConfigError(f"{name} must contain at least 32 bytes")
        if app_env == "production":
            if internal in DEVELOPMENT_SECRETS or page in DEVELOPMENT_SECRETS:
                raise ConfigError("Production must use unique secrets supplied by the deployment environment")
            if urlparse(database_url).password in DEVELOPMENT_DB_PASSWORDS:
                raise ConfigError("Production must use a unique catalog database password")
        default_page = _int(env, "CATALOG_DEFAULT_PAGE_SIZE", 50, 1, 1000)
        max_page = _int(env, "CATALOG_MAX_PAGE_SIZE", 200, 1, 1000)
        if default_page > max_page:
            raise ConfigError("CATALOG_DEFAULT_PAGE_SIZE must not exceed CATALOG_MAX_PAGE_SIZE")
        planning = _int(env, "CATALOG_PLANNING_BATCH_SIZE", 1000, 1, 10000)
        planning_max = _int(env, "CATALOG_MAX_PLANNING_BATCH_SIZE", 5000, 1, 10000)
        if planning > planning_max:
            raise ConfigError("CATALOG_PLANNING_BATCH_SIZE must not exceed CATALOG_MAX_PLANNING_BATCH_SIZE")
        pool_min = _int(env, "CATALOG_DB_POOL_MIN", 1, 0, 100)
        pool_max = _int(env, "CATALOG_DB_POOL_MAX", 10, 1, 200)
        if pool_min > pool_max:
            raise ConfigError("CATALOG_DB_POOL_MIN must not exceed CATALOG_DB_POOL_MAX")
        level = env.get("LOG_LEVEL", "INFO").upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
            raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")
        return cls(
            app_env=app_env,
            database_url=database_url,
            internal_auth_secret=internal.encode("utf-8"),
            page_token_secret=page.encode("utf-8"),
            grpc_port=_int(env, "CATALOG_GRPC_PORT", 50051, 1, 65535),
            metrics_port=_int(env, "CATALOG_METRICS_PORT", 9102, 0, 65535),
            db_pool_min=pool_min,
            db_pool_max=pool_max,
            statement_timeout_ms=_int(env, "CATALOG_STATEMENT_TIMEOUT_MS", 10000, 100, 600000),
            default_page_size=default_page,
            max_page_size=max_page,
            max_batch_ids=_int(env, "CATALOG_MAX_BATCH_IDS", 500, 1, 5000),
            planning_batch_size=planning,
            max_planning_batch_size=planning_max,
            page_token_ttl_seconds=_int(env, "CATALOG_PAGE_TOKEN_TTL_SECONDS", 86400, 60, 30 * 86400),
            max_receive_message_bytes=_int(env, "CATALOG_MAX_RECEIVE_MESSAGE_BYTES", 4 * 1024 * 1024, 1024, 64 * 1024 * 1024),
            max_send_message_bytes=_int(env, "CATALOG_MAX_SEND_MESSAGE_BYTES", 32 * 1024 * 1024, 1024, 256 * 1024 * 1024),
            max_concurrent_rpcs=_int(env, "CATALOG_MAX_CONCURRENT_RPCS", 200, 1, 10000),
            default_deadline_seconds=_float(env, "CATALOG_DEFAULT_DEADLINE_SECONDS", 30.0, 0.1, 600),
            shutdown_grace_seconds=_float(env, "CATALOG_SHUTDOWN_GRACE_SECONDS", 15.0, 0, 300),
            readiness_interval_seconds=_float(env, "CATALOG_READINESS_INTERVAL_SECONDS", 5.0, 0.5, 300),
            dataset_root=Path(env.get("CATALOG_DATASET_ROOT", "/datasets")),
            upload_root=Path(upload_root) if (upload_root := env.get("CATALOG_UPLOAD_ROOT", "").strip()) else None,
            upload_max_bytes=_int(env, "CATALOG_UPLOAD_MAX_BYTES", 2 * 1024 ** 3, 1, 64 * 1024 ** 3),
            upload_timeout_seconds=_float(env, "CATALOG_UPLOAD_TIMEOUT_SECONDS", 3600.0, 1, 86400),
            upload_max_concurrent=_int(env, "CATALOG_UPLOAD_MAX_CONCURRENT", 2, 1, 32),
            import_batch_size=_int(env, "CATALOG_IMPORT_BATCH_SIZE", 500, 1, 20000),
            import_max_failure_ratio=_float(env, "CATALOG_IMPORT_MAX_FAILURE_RATIO", 0.05, 0, 1),
            worker_poll_seconds=_float(env, "CATALOG_WORKER_POLL_SECONDS", 5.0, 0.1, 3600),
            job_lease_seconds=_int(env, "CATALOG_JOB_LEASE_SECONDS", 300, 10, 86400),
            job_max_attempts=_int(env, "CATALOG_JOB_MAX_ATTEMPTS", 3, 1, 100),
            version_retention_count=_int(env, "CATALOG_VERSION_RETENTION_COUNT", 10, 1, 10000),
            log_level=level,
        )
