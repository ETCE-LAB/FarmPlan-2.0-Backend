"""Hardiness zone adapter (fake HTTP) and cached gRPC lookup (disposable PostgreSQL)."""
import asyncio
import io
import json
import urllib.error
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import grpc
import pytest
from analysis.v1 import analysis_pb2, analysis_pb2_grpc

from analysis_support import SECRET, disposable_pool, settings
from farmplan_analysis.auth import METADATA_KEY, sign_caller
from farmplan_analysis.brightsky import ProviderError
from farmplan_analysis.config import ConfigError, Settings
from farmplan_analysis.coordszone import CoordsZoneClient, QuotaExhausted
from farmplan_analysis.grid import hardiness_cell_for
from farmplan_analysis.service import AnalysisService

NOW = datetime(2026, 12, 17, 12, tzinfo=UTC)


class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, headers=None):
    return urllib.error.HTTPError("https://example.test", code, "error", headers or {}, io.BytesIO(b"secret"))


def client_with(responses, **kwargs):
    calls, sleeps = [], []

    def opener(request, timeout):
        calls.append((request.full_url, dict(request.header_items())))
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return Response(item)

    async def sleep(seconds):
        sleeps.append(seconds)

    kwargs.setdefault("clock", lambda: 1000.0)
    return CoordsZoneClient("https://zone.example.test/", opener=opener, sleep=sleep, **kwargs), calls, sleeps


def zone(usda="8b", local="Z8b"):
    return json.dumps({"lat": 1, "lng": 2, "usda_zone": usda, "local_zone": local}).encode()


def lookup(client, lat=52.005, lon=7.605):
    return asyncio.run(client.lookup(lat, lon, now=NOW))


# ----- grid and adapter -----

def test_hardiness_grid_is_finer_and_stable():
    a, b = hardiness_cell_for(52.0051, 7.6052), hardiness_cell_for(52.0099, 7.6099)
    assert a == b and a.cell_id == "grid0.01:14200:18760"
    assert (a.center_lat, a.center_lon) == (52.005, 7.605)
    assert hardiness_cell_for(52.0101, 7.6052) != a


def test_request_and_optional_bearer_key():
    client, calls, _ = client_with([zone()])
    assert lookup(client) == ("8b", "Z8b")
    url, headers = calls[0]
    assert urlsplit(url).path == "/api/v1/zone"
    assert parse_qs(urlsplit(url).query) == {"lat": ["52.0050"], "lng": ["7.6050"]}
    assert "Authorization" not in headers and headers["User-agent"] == "FarmPlan-Backend/hardiness-zone"
    client, calls, _ = client_with([zone()], api_key="k-123")
    lookup(client)
    assert calls[0][1]["Authorization"] == "Bearer k-123"


def test_no_coverage_and_invalid_zones():
    client, _, _ = client_with([zone(None, None)])
    assert lookup(client) == (None, None)
    for bad in (zone("14a"), zone("8c"), zone(8), zone("8b", "<script>"), b"[]", b"not json"):
        client, _, _ = client_with([bad])
        with pytest.raises(ProviderError) as error:
            lookup(client)
        assert error.value.code == "invalid_response"


def test_monthly_quota_refusal_returns_reset_time_without_retrying():
    reset = int((NOW + timedelta(days=14)).timestamp())
    client, calls, _ = client_with([http_error(429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset)})])
    with pytest.raises(QuotaExhausted) as error:
        lookup(client)
    assert error.value.retry_at == datetime.fromtimestamp(reset, UTC) and len(calls) == 1
    far = int((NOW + timedelta(days=400)).timestamp())
    client, _, _ = client_with([http_error(429, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(far)})])
    with pytest.raises(QuotaExhausted) as error:
        lookup(client)
    assert error.value.retry_at == NOW + timedelta(days=32)


def test_short_rate_limit_and_transient_errors_retry_bounded():
    burst = {"X-RateLimit-Remaining": "5", "X-RateLimit-Reset": str(int(NOW.timestamp()) + 1)}
    client, calls, sleeps = client_with([http_error(429, burst), http_error(503), zone()], backoff_seconds=1)
    assert lookup(client) == ("8b", "Z8b") and len(calls) == 3 and 1 in sleeps and 2 in sleeps
    client, _, _ = client_with([http_error(429, burst)] * 3, max_retries=2)
    with pytest.raises(QuotaExhausted) as error:
        lookup(client)
    assert error.value.retry_at == NOW + timedelta(minutes=1)
    client, _, _ = client_with([urllib.error.URLError("down")] * 3, max_retries=2)
    with pytest.raises(ProviderError) as error:
        lookup(client)
    assert (error.value.code, error.value.retryable) == ("provider_unavailable", True)


@pytest.mark.parametrize("status,code", [(401, "provider_unauthorized"), (403, "provider_unauthorized"), (422, "provider_rejected")])
def test_rejections_are_permanent_and_sanitized(status, code):
    client, calls, _ = client_with([http_error(status)])
    with pytest.raises(ProviderError) as error:
        lookup(client)
    assert (error.value.code, error.value.retryable, len(calls)) == (code, False, 1)
    assert "secret" not in str(error.value)


def test_client_spaces_requests_to_respect_the_per_second_limit():
    times = iter([0.0, 0.05, 0.05])
    client, _, sleeps = client_with([zone(), zone()], min_interval_seconds=0.15, clock=lambda: next(times))
    lookup(client)
    lookup(client)
    assert sleeps == [pytest.approx(0.1)]


def test_hardiness_configuration():
    current = settings(HARDINESS_API_KEY="secret-key")
    assert current.hardiness_base_url == "https://coords.zone" and current.hardiness_api_key == "secret-key"
    assert "secret-key" not in repr(current)
    base = {"APP_ENV": "production", "ANALYSIS_DATABASE_URL": "postgresql://x", "INTERNAL_AUTH_SECRET": "p" * 40}
    with pytest.raises(ConfigError):
        Settings.from_env({**base, "HARDINESS_PROVIDER_BASE_URL": "http://coords.zone"})
    with pytest.raises(ConfigError):
        Settings.from_env({**base, "HARDINESS_MIN_INTERVAL_SECONDS": "0.01"})


# ----- cached gRPC lookup -----

class FakeZones:
    def __init__(self):
        self.calls, self.errors = [], []

    async def lookup(self, latitude, longitude):
        self.calls.append((latitude, longitude))
        await asyncio.sleep(0.01)
        if self.errors:
            raise self.errors.pop(0)
        return (None, None) if latitude < 1 else ("8b", "Z8b")


def caller(subject="farm-service", typ="service", role="service"):
    return ((METADATA_KEY, sign_caller(SECRET.encode(), subject, typ, role, "farm-service")),)


def request(lat, lon):
    return analysis_pb2.GetHardinessZoneRequest(latitude=lat, longitude=lon)


@pytest.mark.asyncio
async def test_lookup_is_cached_per_cell_authorized_and_quota_aware():
    async with disposable_pool() as pool:
        zones = FakeZones()
        server = grpc.aio.server()
        analysis_pb2_grpc.add_AnalysisServiceServicer_to_server(AnalysisService(pool, settings(), zones), server)
        port = server.add_insecure_port("127.0.0.1:0")
        await server.start()
        channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        stub = analysis_pb2_grpc.AnalysisServiceStub(channel)
        try:
            first = await stub.GetHardinessZone(request(52.0051, 7.6052), metadata=caller(), timeout=5)
            assert (first.status, first.usda_zone, first.local_zone, first.cached) == ("available", "8b", "Z8b", False)
            assert first.cell_id == "grid0.01:14200:18760" and "coords.zone" in first.attribution
            assert zones.calls == [(52.005, 7.605)]  # cell centre, not the Field point
            # Same cell (other Field or other user): served from the cache, no provider call.
            again = await stub.GetHardinessZone(request(52.0095, 7.6095), metadata=caller(), timeout=5)
            assert again.cached and again.usda_zone == "8b" and len(zones.calls) == 1
            # Concurrent misses for one new cell trigger a single provider call.
            results = await asyncio.gather(*[stub.GetHardinessZone(request(48.1411, 11.5811), metadata=caller(), timeout=5)
                                             for _ in range(5)])
            assert len(zones.calls) == 2 and sum(not r.cached for r in results) == 1
            ocean = await stub.GetHardinessZone(request(0.5, -30), metadata=caller(), timeout=5)
            assert ocean.status == "no_coverage" and not ocean.HasField("usda_zone")
            assert await pool.fetchval("SELECT count(*) FROM hardiness_zone_cell") == 3

            for metadata, code in [((), grpc.StatusCode.UNAUTHENTICATED),
                                   (caller("00000000-0000-0000-0000-000000000007", "user", "user"), grpc.StatusCode.PERMISSION_DENIED),
                                   (caller("00000000-0000-0000-0000-000000000007", "guest", "guest"), grpc.StatusCode.PERMISSION_DENIED)]:
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.GetHardinessZone(request(52, 7), metadata=metadata, timeout=5)
                assert error.value.code() == code
            with pytest.raises(grpc.aio.AioRpcError) as error:
                await stub.GetHardinessZone(request(91, 7), metadata=caller(), timeout=5)
            assert error.value.code() == grpc.StatusCode.INVALID_ARGUMENT

            zones.errors = [ProviderError("provider_unavailable", True), ProviderError("provider_unauthorized", False)]
            for code in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.FAILED_PRECONDITION):
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.GetHardinessZone(request(50.5, 9.5), metadata=caller(), timeout=5)
                assert error.value.code() == code
            assert await pool.fetchval("SELECT count(*) FROM hardiness_zone_cell") == 3  # errors are not cached

            # Quota refusal blocks further provider calls until the reset; cached cells still work.
            reset = datetime.now(UTC) + timedelta(days=10)
            zones.errors = [QuotaExhausted(reset)]
            calls = len(zones.calls)
            for _ in range(2):
                with pytest.raises(grpc.aio.AioRpcError) as error:
                    await stub.GetHardinessZone(request(51.5, 9.5), metadata=caller(), timeout=5)
                assert error.value.code() == grpc.StatusCode.RESOURCE_EXHAUSTED
                retry = [v for k, v in error.value.trailing_metadata() if k == "retry-after-seconds"][0]
                assert 9 * 86400 < int(retry) <= 10 * 86400
            assert len(zones.calls) == calls + 1
            cached = await stub.GetHardinessZone(request(52.0051, 7.6052), metadata=caller(), timeout=5)
            assert cached.cached and cached.usda_zone == "8b"
        finally:
            await channel.close()
            await server.stop(0)
