"""Environment configuration for the Analysis server and weather worker."""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from urllib.parse import urlparse

DEVELOPMENT_SECRET = "local-development-only-internal-auth-secret-change-me"
# Bright Sky serves historical observations from 2010-01-01 onwards.
PROVIDER_EARLIEST_MONTH = date(2010, 1, 1)


class ConfigError(RuntimeError):
    pass


def _int(env, key, default, low, high):
    try:
        value = int(env.get(key, default))
    except ValueError:
        raise ConfigError(f"{key} must be an integer") from None
    if not low <= value <= high:
        raise ConfigError(f"{key} must be between {low} and {high}")
    return value


def _float(env, key, default, low, high):
    try:
        value = float(env.get(key, default))
    except ValueError:
        raise ConfigError(f"{key} must be a number") from None
    if not low <= value <= high:
        raise ConfigError(f"{key} must be between {low} and {high}")
    return value


def _month(env, key, default: date) -> date:
    text = env.get(key, default.strftime("%Y-%m"))
    try:
        year, month = (int(part) for part in text.split("-"))
        value = date(year, month, 1)
    except ValueError:
        raise ConfigError(f"{key} must be YYYY-MM") from None
    if value < PROVIDER_EARLIEST_MONTH:
        raise ConfigError(f"{key} must not be earlier than 2010-01")
    return value


def _base_url(env, key, default, app_env) -> str:
    value = env.get(key, default)
    parsed = urlparse(value)
    if parsed.scheme not in ("https", "http") or not parsed.netloc or parsed.query or parsed.fragment:
        raise ConfigError(f"{key} must be an absolute URL")
    if parsed.scheme != "https" and app_env not in ("development", "test"):
        raise ConfigError(f"{key} must use https outside development")
    return value


@dataclass(frozen=True, repr=False)
class Settings:
    app_env: str
    database_url: str
    internal_secret: bytes
    grpc_port: int
    allowed_services: frozenset[str]
    hardiness_base_url: str
    hardiness_api_key: str
    hardiness_timeout_seconds: float
    hardiness_min_interval_seconds: float
    provider_base_url: str
    http_timeout_seconds: float
    http_max_retries: int
    request_interval_seconds: float
    max_distance_m: int
    archive_start: date
    job_max_attempts: int
    job_lease_seconds: int
    worker_poll_seconds: float
    refresh_delay_days: int
    failed_reset_cooldown_seconds: int
    log_level: str

    @classmethod
    def from_env(cls, env=None, require_database: bool = True) -> "Settings":
        env = dict(os.environ if env is None else env)
        app_env = env.get("APP_ENV", "development")
        database_url = env.get("ANALYSIS_DATABASE_URL", "")
        if require_database and not database_url:
            raise ConfigError("ANALYSIS_DATABASE_URL is required")
        secret = env.get("INTERNAL_AUTH_SECRET", "")
        if not secret and app_env in ("development", "test"):
            secret = DEVELOPMENT_SECRET
        if len(secret.encode("utf-8")) < 32:
            raise ConfigError("INTERNAL_AUTH_SECRET must contain at least 32 bytes")
        if app_env == "production" and secret == DEVELOPMENT_SECRET:
            raise ConfigError("Production must use a unique INTERNAL_AUTH_SECRET")
        base_url = _base_url(env, "WEATHER_PROVIDER_BASE_URL", "https://api.brightsky.dev", app_env)
        hardiness_url = _base_url(env, "HARDINESS_PROVIDER_BASE_URL", "https://coords.zone", app_env)
        services = frozenset(s.strip() for s in env.get("ANALYSIS_ALLOWED_SERVICES", "farm-service").split(",") if s.strip())
        return cls(
            app_env=app_env,
            database_url=database_url,
            internal_secret=secret.encode("utf-8"),
            grpc_port=_int(env, "ANALYSIS_GRPC_PORT", 50051, 1, 65535),
            allowed_services=services,
            hardiness_base_url=hardiness_url,
            hardiness_api_key=env.get("HARDINESS_API_KEY", "").strip(),
            hardiness_timeout_seconds=_float(env, "HARDINESS_HTTP_TIMEOUT_SECONDS", 10, 1, 60),
            hardiness_min_interval_seconds=_float(env, "HARDINESS_MIN_INTERVAL_SECONDS", 0.15, 0.1, 60),
            provider_base_url=base_url,
            http_timeout_seconds=_float(env, "WEATHER_HTTP_TIMEOUT_SECONDS", 30, 1, 120),
            http_max_retries=_int(env, "WEATHER_HTTP_MAX_RETRIES", 3, 0, 10),
            request_interval_seconds=_float(env, "WEATHER_REQUEST_INTERVAL_SECONDS", 1.0, 0, 60),
            max_distance_m=_int(env, "WEATHER_MAX_DISTANCE_M", 50_000, 1_000, 500_000),
            archive_start=_month(env, "WEATHER_ARCHIVE_START", PROVIDER_EARLIEST_MONTH),
            job_max_attempts=_int(env, "WEATHER_JOB_MAX_ATTEMPTS", 5, 1, 50),
            job_lease_seconds=_int(env, "WEATHER_JOB_LEASE_SECONDS", 300, 30, 3600),
            worker_poll_seconds=_float(env, "WEATHER_WORKER_POLL_SECONDS", 10, 0.05, 3600),
            refresh_delay_days=_int(env, "WEATHER_REFRESH_DELAY_DAYS", 3, 0, 27),
            failed_reset_cooldown_seconds=_int(env, "WEATHER_FAILED_RESET_COOLDOWN_SECONDS", 3600, 0, 7 * 86400),
            log_level=env.get("LOG_LEVEL", "INFO"),
        )

    def __repr__(self) -> str:  # never expose secrets or the provider key in logs
        return f"Settings(app_env={self.app_env!r}, grpc_port={self.grpc_port})"
