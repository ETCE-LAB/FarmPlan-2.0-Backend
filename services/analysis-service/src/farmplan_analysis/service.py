"""Analysis gRPC service: weather archive registration and monthly reads."""
from __future__ import annotations

import asyncio
import json
import logging
import zlib
from datetime import UTC, date, datetime

import grpc
from analysis.v1 import analysis_pb2, analysis_pb2_grpc

from . import auth, repository
from . import coordszone
from .brightsky import ATTRIBUTION, ProviderError
from .config import Settings
from .coordszone import CoordsZoneClient, QuotaExhausted
from .grid import InvalidCoordinate, cell_for, hardiness_cell_for

logger = logging.getLogger("farmplan_analysis.service")

_COUNTS = ("temperature_days", "frost_days", "ice_days", "summer_days", "hot_days", "precipitation_days")
_OPTIONAL = (
    "temperature_mean_c", "temperature_min_c", "temperature_max_c", "daily_min_mean_c", "daily_max_mean_c",
    "growing_degree_days_base5", "growing_degree_days_base10", "precipitation_mm", "precipitation_max_day_mm",
    "sunshine_hours", "solar_kwh_m2", "relative_humidity_mean_pct", "dew_point_mean_c", "pressure_msl_mean_hpa",
    "cloud_cover_mean_pct", "wind_speed_mean_kmh", "wind_gust_max_kmh", "wind_direction_prevailing_deg",
    "max_station_distance_m",
)


def _month_text(value: date | None) -> str:
    return value.strftime("%Y-%m-%d") if value else ""


def archive_message(row) -> analysis_pb2.WeatherArchive:
    return analysis_pb2.WeatherArchive(
        cell_id=row["cell_id"], grid_degrees=row["grid_degrees"], center_latitude=row["center_lat"],
        center_longitude=row["center_lon"], status=row["status"], first_month=_month_text(row["archive_start"]),
        fetched_through=_month_text(row["fetched_through"]), last_error=row["last_error"] or "",
        provider=row["provider"], attribution=ATTRIBUTION,
    )


def month_message(row) -> analysis_pb2.MonthlyWeather:
    coverage = row["coverage"]
    coverage = json.loads(coverage) if isinstance(coverage, str) else coverage
    message = analysis_pb2.MonthlyWeather(
        month=row["month"].strftime("%Y-%m"), hours_in_month=row["hours_in_month"],
        coverage={k: int(v) for k, v in coverage.items()}, dwd_station_ids=list(row["dwd_station_ids"]),
        **{name: row[name] for name in _COUNTS},
    )
    for name in _OPTIONAL:
        if row[name] is not None:
            setattr(message, name, row[name])
    return message


def parse_month(text: str) -> date | None:
    if not text:
        return None
    try:
        year, month = (int(part) for part in text.split("-"))
        if len(text) != 7:
            raise ValueError
        return date(year, month, 1)
    except ValueError:
        raise InvalidCoordinate("months must be YYYY-MM") from None


def hardiness_message(row, cached: bool) -> analysis_pb2.GetHardinessZoneResponse:
    message = analysis_pb2.GetHardinessZoneResponse(
        cell_id=row["cell_id"], grid_degrees=row["grid_degrees"], center_latitude=row["center_lat"],
        center_longitude=row["center_lon"], status=row["status"], provider=row["provider"],
        attribution=coordszone.ATTRIBUTION, fetched_at=row["fetched_at"].astimezone(UTC).isoformat(), cached=cached)
    if row["usda_zone"] is not None:
        message.usda_zone = row["usda_zone"]
    if row["local_zone"] is not None:
        message.local_zone = row["local_zone"]
    return message


class AnalysisService(analysis_pb2_grpc.AnalysisServiceServicer):
    def __init__(self, pool, settings: Settings, hardiness_client: CoordsZoneClient | None = None):
        self.pool = pool
        self.settings = settings
        self.hardiness = hardiness_client or CoordsZoneClient(
            settings.hardiness_base_url, api_key=settings.hardiness_api_key,
            timeout=settings.hardiness_timeout_seconds, min_interval_seconds=settings.hardiness_min_interval_seconds)
        # Striped per-cell locks: concurrent misses for one cell trigger one provider call.
        self._cell_locks = [asyncio.Lock() for _ in range(64)]

    async def _caller(self, context) -> auth.Caller:
        token = dict(context.invocation_metadata() or ()).get(auth.METADATA_KEY)
        try:
            return auth.verify_caller(self.settings.internal_secret, token)
        except auth.Unauthenticated:
            await context.abort(grpc.StatusCode.UNAUTHENTICATED, "A valid caller context is required.")

    async def _authorize(self, context, rule) -> None:
        caller = await self._caller(context)
        try:
            rule(caller, self.settings.allowed_services)
        except auth.PermissionDenied:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, "Caller is not allowed to use this operation.")

    async def EnsureWeatherArchive(self, request, context):
        await self._authorize(context, auth.require_service)
        try:
            cell = cell_for(request.latitude, request.longitude)
        except InvalidCoordinate:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid coordinates.")
        async with self.pool.acquire() as conn:
            row = await repository.ensure_cell(conn, cell, self.settings.archive_start,
                                               self.settings.failed_reset_cooldown_seconds)
        if row["created"]:
            logger.info("weather_archive_registered", extra={"cell": cell.cell_id})
        return analysis_pb2.EnsureWeatherArchiveResponse(archive=archive_message(row), created=row["created"])

    async def GetMonthlyWeather(self, request, context):
        await self._authorize(context, auth.require_service_or_registered)
        try:
            cell = cell_for(request.latitude, request.longitude)
            first, last = parse_month(request.from_month), parse_month(request.to_month)
        except InvalidCoordinate:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid coordinates or month bounds.")
        if first and last and first > last:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "from_month must not be after to_month.")
        async with self.pool.acquire() as conn:
            row = await repository.get_cell(conn, cell.cell_id)
            if row is None:
                return analysis_pb2.GetMonthlyWeatherResponse()
            months = await repository.list_months(conn, cell.cell_id, first, last)
        return analysis_pb2.GetMonthlyWeatherResponse(archive=archive_message(row),
                                                      months=[month_message(m) for m in months])

    async def _quota_abort(self, context, until: datetime) -> None:
        seconds = max(1, int((until - datetime.now(UTC)).total_seconds()))
        context.set_trailing_metadata((("retry-after-seconds", str(seconds)),))
        await context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "Hardiness provider quota exhausted.")

    async def GetHardinessZone(self, request, context):
        await self._authorize(context, auth.require_service)
        try:
            cell = hardiness_cell_for(request.latitude, request.longitude)
        except InvalidCoordinate:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, "Invalid coordinates.")
        async with self._cell_locks[zlib.crc32(cell.cell_id.encode()) % len(self._cell_locks)]:
            async with self.pool.acquire() as conn:
                row = await repository.get_hardiness(conn, cell.cell_id)
                blocked = None if row else await repository.quota_blocked_until(conn, coordszone.PROVIDER)
            if row is not None:
                return hardiness_message(row, cached=True)
            if blocked is not None:
                await self._quota_abort(context, blocked)
            try:
                usda, local = await self.hardiness.lookup(cell.center_lat, cell.center_lon)
            except QuotaExhausted as error:
                async with self.pool.acquire() as conn:
                    await repository.block_provider(conn, coordszone.PROVIDER, error.retry_at)
                logger.warning("hardiness_quota_exhausted")
                await self._quota_abort(context, error.retry_at)
            except ProviderError as error:
                logger.warning("hardiness_provider_failed", extra={"code": error.code})
                code = grpc.StatusCode.UNAVAILABLE if error.retryable else grpc.StatusCode.FAILED_PRECONDITION
                await context.abort(code, error.code)
            async with self.pool.acquire() as conn:
                row = await repository.store_hardiness(conn, cell, usda, local, coordszone.PROVIDER)
        return hardiness_message(row, cached=False)
