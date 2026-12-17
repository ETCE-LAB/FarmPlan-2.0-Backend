"""coords.zone plant hardiness zone adapter.

Quota (as published on December 17, 2026): 100 requests/month without a key, 1,000/month
with a free key, at most 10 requests/second. Requests beyond the monthly quota are refused
with 429, never billed, unless the key's account has a paid subscription. This adapter
never subscribes or pays; `HARDINESS_API_KEY` is optional and sent only as a Bearer token.
Only a grid-cell centre is sent; responses are validated and never logged.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta

from .brightsky import ProviderError, _default_open

PROVIDER = "coords.zone"
ATTRIBUTION = "Plant hardiness zone: coords.zone (modelled; verify locally before critical decisions)"
USER_AGENT = "FarmPlan-Backend/hardiness-zone"
USDA_ZONE = re.compile(r"^(?:[1-9]|1[0-3])[ab]$")
LOCAL_ZONE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .+\-]{0,15}$")
MAX_QUOTA_WAIT = timedelta(days=32)


class QuotaExhausted(Exception):
    def __init__(self, retry_at: datetime):
        super().__init__("quota_exhausted")
        self.retry_at = retry_at


class CoordsZoneClient:
    def __init__(self, base_url: str, *, api_key: str = "", timeout: float = 10.0, max_retries: int = 2,
                 backoff_seconds: float = 1.0, min_interval_seconds: float = 0.15, max_bytes: int = 64 * 1024,
                 opener=_default_open, sleep=asyncio.sleep, clock=time.monotonic):
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.min_interval_seconds = min_interval_seconds
        self.max_bytes = max_bytes
        self._open = opener
        self._sleep = sleep
        self._clock = clock
        self._throttle = asyncio.Lock()
        self._last_request = None

    def url(self, latitude: float, longitude: float) -> str:
        return f"{self.base_url}/api/v1/zone?" + urllib.parse.urlencode({"lat": f"{latitude:.4f}", "lng": f"{longitude:.4f}"})

    def _get(self, url: str):
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        request = urllib.request.Request(url, headers=headers)
        try:
            with self._open(request, self.timeout) as response:
                body = response.read(self.max_bytes + 1)
        except urllib.error.HTTPError as error:
            headers = {k.lower(): v for k, v in (error.headers or {}).items()}
            error.close()
            return error.code, None, headers
        if len(body) > self.max_bytes:
            raise ProviderError("response_too_large", retryable=False)
        return 200, body, {}

    async def _respect_rate_limit(self) -> None:
        async with self._throttle:
            if self._last_request is not None:
                wait = self.min_interval_seconds - (self._clock() - self._last_request)
                if wait > 0:
                    await self._sleep(wait)
            self._last_request = self._clock()

    async def lookup(self, latitude: float, longitude: float, now: datetime | None = None) -> tuple[str | None, str | None]:
        """Return (usda_zone, local_zone); both None where the provider has no coverage."""
        url = self.url(latitude, longitude)
        attempt = 0
        while True:
            attempt += 1
            await self._respect_rate_limit()
            try:
                status, body, headers = await asyncio.to_thread(self._get, url)
            except ProviderError:
                raise
            except (urllib.error.URLError, TimeoutError, OSError):
                status, body, headers = None, None, {}
            if status == 200:
                return self._parse(body)
            if status == 429:
                retry_at = self._quota_reset(headers, now or datetime.now(UTC))
                if retry_at is not None:
                    raise QuotaExhausted(retry_at)
            elif status in (401, 403):
                raise ProviderError("provider_unauthorized", retryable=False)
            elif status is not None and status not in (408,) and status < 500:
                raise ProviderError("provider_rejected", retryable=False)
            if attempt > self.max_retries:
                if status == 429:
                    raise QuotaExhausted((now or datetime.now(UTC)) + timedelta(minutes=1))
                raise ProviderError("provider_unavailable", retryable=True)
            await self._sleep(self.backoff_seconds * (2 ** (attempt - 1)))

    @staticmethod
    def _quota_reset(headers: dict, now: datetime) -> datetime | None:
        """Monthly quota refusal (remaining 0, reset more than a minute away) or None."""
        try:
            remaining = int(headers.get("x-ratelimit-remaining", ""))
            reset = datetime.fromtimestamp(int(headers.get("x-ratelimit-reset", "")), UTC)
        except (TypeError, ValueError, OverflowError, OSError):
            return None
        if remaining > 0 or reset <= now + timedelta(minutes=1):
            return None
        return min(reset, now + MAX_QUOTA_WAIT)

    @staticmethod
    def _parse(body: bytes) -> tuple[str | None, str | None]:
        try:
            payload = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            raise ProviderError("invalid_response", retryable=True) from None
        if not isinstance(payload, dict):
            raise ProviderError("invalid_response", retryable=True)
        usda, local = payload.get("usda_zone"), payload.get("local_zone")
        if usda is not None and (not isinstance(usda, str) or not USDA_ZONE.fullmatch(usda)):
            raise ProviderError("invalid_response", retryable=True)
        if local is not None and (not isinstance(local, str) or not LOCAL_ZONE.fullmatch(local)):
            raise ProviderError("invalid_response", retryable=True)
        return usda, local
