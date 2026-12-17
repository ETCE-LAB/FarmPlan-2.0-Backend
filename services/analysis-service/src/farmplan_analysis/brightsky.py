"""Bright Sky (DWD open data) adapter with timeouts, bounded retries and size limits.

Bright Sky is free and needs no API key; the DWD terms of use apply and require source
attribution. Requests carry only the grid-cell centre and a date range: no Farm, user
or exact Farm coordinate leaves the service. Raw provider payloads are never logged.
"""
from __future__ import annotations

import asyncio
import json
import logging
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta

logger = logging.getLogger("farmplan_analysis.brightsky")

PROVIDER = "brightsky"
ATTRIBUTION = "Source: Deutscher Wetterdienst (DWD), retrieved via Bright Sky (brightsky.dev)"
USER_AGENT = "FarmPlan-Backend/weather-archive"
MAX_RECORDS = 9000  # one leap year of hourly records plus the inclusive end hour


class ProviderError(Exception):
    """Sanitized provider failure; `code` is safe to persist and expose."""

    def __init__(self, code: str, retryable: bool):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _default_open(request, timeout):
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - https enforced by config


class BrightSkyClient:
    def __init__(self, base_url: str, *, timeout: float = 30.0, max_retries: int = 3,
                 backoff_seconds: float = 2.0, max_bytes: int = 16 * 1024 * 1024,
                 max_distance_m: int = 50_000, opener=_default_open, sleep=asyncio.sleep):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.max_bytes = max_bytes
        self.max_distance_m = max_distance_m
        self._open = opener
        self._sleep = sleep

    def url(self, latitude: float, longitude: float, start: datetime, end: datetime) -> str:
        query = urllib.parse.urlencode({
            "lat": f"{latitude:.4f}", "lon": f"{longitude:.4f}",
            # last_date is inclusive at the provider; stop one hour before `end`.
            "date": start.isoformat(), "last_date": (end - timedelta(hours=1)).isoformat(),
            "units": "dwd", "tz": "Etc/UTC", "max_dist": str(self.max_distance_m),
        })
        return f"{self.base_url}/weather?{query}"

    def _get(self, url: str):
        request = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": USER_AGENT})
        try:
            with self._open(request, self.timeout) as response:
                body = response.read(self.max_bytes + 1)
        except urllib.error.HTTPError as error:
            retry_after = error.headers.get("Retry-After") if error.headers else None
            error.close()
            return error.code, None, retry_after
        if len(body) > self.max_bytes:
            raise ProviderError("response_too_large", retryable=False)
        return 200, body, None

    async def fetch(self, latitude: float, longitude: float, start: datetime, end: datetime) -> dict:
        """Hourly records for [start, end). Returns empty lists when no station is in range."""
        url = self.url(latitude, longitude, start, end)
        attempt = 0
        while True:
            attempt += 1
            retry_after = None
            try:
                status, body, retry_after = await asyncio.to_thread(self._get, url)
            except ProviderError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                status, body = None, None
            if status == 200:
                return self._parse(body)
            if status == 404:
                # Bright Sky answers 404 "No sources match your criteria" when no station
                # lies within max_dist or no data exists for the range.
                return {"weather": [], "sources": []}
            if status is not None and status not in (408, 429) and status < 500:
                raise ProviderError("provider_rejected", retryable=False)
            if attempt > self.max_retries:
                raise ProviderError("provider_unavailable", retryable=True)
            delay = self.backoff_seconds * (2 ** (attempt - 1))
            if retry_after and retry_after.isdigit():
                delay = max(delay, min(int(retry_after), 60))
            logger.warning("weather_provider_retry", extra={"attempt": attempt, "status": status or "network"})
            await self._sleep(delay)

    @staticmethod
    def _parse(body: bytes) -> dict:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise ProviderError("invalid_response", retryable=True) from None
        if (not isinstance(payload, dict) or not isinstance(payload.get("weather"), list)
                or not isinstance(payload.get("sources"), list) or len(payload["weather"]) > MAX_RECORDS):
            raise ProviderError("invalid_response", retryable=True)
        return {"weather": payload["weather"], "sources": payload["sources"]}
