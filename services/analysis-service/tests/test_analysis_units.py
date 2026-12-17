"""Grid, aggregation, provider adapter and configuration units (no network, no database)."""
import asyncio
import io
import json
import math
import urllib.error
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

from analysis_support import hourly, settings, source, utc
from farmplan_analysis.aggregate import add_months, aggregate_months, hours_in_month
from farmplan_analysis.brightsky import BrightSkyClient, ProviderError
from farmplan_analysis.config import ConfigError, Settings
from farmplan_analysis.grid import InvalidCoordinate, cell_for
from farmplan_analysis.worker import last_complete_month_end, retry_delay, year_chunks


# ----- grid -----

def test_nearby_points_share_one_cell_and_cell_centre_is_inside():
    a, b = cell_for(52.0, 7.6), cell_for(52.2, 7.74)
    assert a == b
    assert a.cell_id == "grid0.25:568:750"
    assert (a.center_lat, a.center_lon) == (52.125, 7.625)
    assert abs(a.center_lat - 52.0) <= 0.125 and abs(a.center_lon - 7.6) <= 0.125


def test_cell_edges_and_axis_order_are_explicit():
    assert cell_for(52.25, 7.6) != cell_for(52.2499, 7.6)
    # Swapping latitude/longitude yields a different cell, never the same archive.
    assert cell_for(7.6, 52.0) != cell_for(52.0, 7.6)
    assert cell_for(10, 180).cell_id == cell_for(10, -180).cell_id
    assert cell_for(-89.99, -179.99).lat_index == 0


@pytest.mark.parametrize("lat,lon", [(90, 0), (-90, 0), (0, 180.01), (math.nan, 0), (0, math.inf), (True, 0), ("52", 7)])
def test_invalid_coordinates_are_rejected(lat, lon):
    with pytest.raises(InvalidCoordinate):
        cell_for(lat, lon)


# ----- aggregation -----

def test_monthly_statistics_from_hourly_records():
    start, end = utc(2020, 2, 1), utc(2020, 3, 1)

    def temperature(ts):  # day 1-10: frost night (-2..), others mild; one hot afternoon on day 20
        if ts.day <= 10:
            return -2.0 if ts.hour < 12 else 4.0
        if ts.day == 20 and ts.hour == 14:
            return 31.0
        return 12.0

    def precipitation(ts):
        return 2.0 if ts.day == 5 and ts.hour == 0 else 0.0

    payload = {"sources": [source()], "weather": hourly(start, end, temperature=temperature, precipitation=precipitation,
                                                         sunshine=lambda ts: 60.0 if 8 <= ts.hour < 16 else 0.0)}
    stats = aggregate_months(payload, date(2020, 2, 1), date(2020, 3, 1))
    month = stats[date(2020, 2, 1)]
    assert month["hours_in_month"] == 29 * 24 == hours_in_month(date(2020, 2, 1))
    assert month["coverage"]["temperature"] == 696
    assert month["temperature_min_c"] == -2.0 and month["temperature_max_c"] == 31.0
    assert month["temperature_days"] == 29
    assert month["frost_days"] == 10 and month["ice_days"] == 0
    assert month["hot_days"] == 1 and month["summer_days"] == 1
    assert month["precipitation_mm"] == 2.0 and month["precipitation_days"] == 1
    assert month["precipitation_max_day_mm"] == 2.0
    assert month["sunshine_hours"] == 29 * 8
    assert month["solar_kwh_m2"] == pytest.approx(696 * 0.1, abs=0.01)
    assert month["wind_direction_prevailing_deg"] == 270.0
    assert month["dwd_station_ids"] == ["01766"] and month["max_station_distance_m"] == 16365.0
    # Growing degree days: 10 days at mean 1 °C contribute 0; 19 days at ~12 °C.
    assert month["growing_degree_days_base5"] == pytest.approx(19 * 7 + 19 / 24, abs=0.2)


def test_forecasts_outside_range_duplicates_and_incomplete_days_are_handled():
    start = utc(2021, 6, 1)
    observed = hourly(start, start + timedelta(hours=10), temperature=-5.0)  # one incomplete day only
    duplicate = dict(observed[0], temperature=99.0)
    forecast = hourly(utc(2021, 6, 2), utc(2021, 6, 3), source_id=2, temperature=40.0)
    outside = hourly(utc(2021, 7, 1), utc(2021, 7, 2))
    payload = {"sources": [source(), source(2, "X", "forecast")], "weather": observed + [duplicate] + forecast + outside}
    stats = aggregate_months(payload, date(2021, 6, 1), date(2021, 7, 1))
    assert list(stats) == [date(2021, 6, 1)]
    month = stats[date(2021, 6, 1)]
    assert month["coverage"]["temperature"] == 10
    assert month["temperature_max_c"] == -5.0  # duplicate and forecast ignored
    assert month["temperature_days"] == 0 and month["frost_days"] == 0
    assert month["daily_min_mean_c"] is None and month["growing_degree_days_base5"] is None


def test_missing_values_produce_none_not_zero():
    start = utc(2015, 1, 1)
    payload = {"sources": [source()], "weather": hourly(start, start + timedelta(days=1), sunshine=None, solar=None,
                                                         wind_speed=None, wind_gust_speed=None)}
    month = aggregate_months(payload, date(2015, 1, 1), date(2015, 2, 1))[date(2015, 1, 1)]
    assert month["sunshine_hours"] is None and month["solar_kwh_m2"] is None
    assert month["wind_speed_mean_kmh"] is None and month["wind_direction_prevailing_deg"] is None
    assert month["coverage"]["sunshine"] == 0
    assert aggregate_months({"weather": [], "sources": []}, date(2015, 1, 1), date(2015, 2, 1)) == {}


def test_month_and_chunk_helpers():
    assert add_months(date(2010, 12, 1), 1) == date(2011, 1, 1)
    assert add_months(date(2010, 1, 1), -1) == date(2009, 12, 1)
    assert list(year_chunks(date(2010, 11, 1), date(2012, 3, 1))) == [
        (date(2010, 11, 1), date(2011, 1, 1)), (date(2011, 1, 1), date(2012, 1, 1)), (date(2012, 1, 1), date(2012, 3, 1))]
    assert list(year_chunks(date(2012, 3, 1), date(2012, 3, 1))) == []
    assert last_complete_month_end(datetime(2026, 12, 17)) == date(2026, 12, 1)
    assert retry_delay(1) == 60 and retry_delay(20) == 6 * 3600


# ----- Bright Sky adapter -----

class Response(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(code, retry_after=None):
    headers = {"Retry-After": retry_after} if retry_after else {}
    return urllib.error.HTTPError("https://example.test", code, "error", headers, io.BytesIO(b"secret body"))


def client_with(responses, **kwargs):
    calls, sleeps = [], []

    def opener(request, timeout):
        calls.append((request.full_url, dict(request.header_items()), timeout))
        item = responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return Response(item)

    async def sleep(seconds):
        sleeps.append(seconds)

    return BrightSkyClient("https://api.example.test/", opener=opener, sleep=sleep, **kwargs), calls, sleeps


def body(weather=(), sources=()):
    return json.dumps({"weather": list(weather), "sources": list(sources)}).encode()


def test_request_contains_only_cell_point_range_and_explicit_units():
    client, calls, _ = client_with([body()], timeout=7)
    asyncio.run(client.fetch(52.125, 7.625, utc(2010, 1, 1), utc(2011, 1, 1)))
    url, headers, timeout = calls[0]
    query = parse_qs(urlsplit(url).query)
    assert urlsplit(url).path == "/weather" and timeout == 7
    assert query == {"lat": ["52.1250"], "lon": ["7.6250"], "date": ["2010-01-01T00:00:00+00:00"],
                     "last_date": ["2010-12-31T23:00:00+00:00"], "units": ["dwd"], "tz": ["Etc/UTC"],
                     "max_dist": ["50000"]}
    assert headers["User-agent"] == "FarmPlan-Backend/weather-archive"


def test_no_station_404_is_empty_coverage_not_an_error():
    client, _, _ = client_with([http_error(404)])
    assert asyncio.run(client.fetch(0, -30, utc(2020, 1, 1), utc(2021, 1, 1))) == {"weather": [], "sources": []}


def test_transient_errors_retry_with_bounded_backoff_and_retry_after():
    client, calls, sleeps = client_with([http_error(503), http_error(429, "5"), urllib.error.URLError("down"), body()],
                                        backoff_seconds=1)
    assert asyncio.run(client.fetch(1, 1, utc(2020, 1, 1), utc(2020, 2, 1)))["weather"] == []
    assert len(calls) == 4 and sleeps == [1, 5, 4]


def test_exhausted_retries_and_rejections_are_sanitized():
    client, calls, _ = client_with([http_error(500)] * 3, max_retries=2)
    with pytest.raises(ProviderError) as error:
        asyncio.run(client.fetch(1, 1, utc(2020, 1, 1), utc(2020, 2, 1)))
    assert (error.value.code, error.value.retryable, len(calls)) == ("provider_unavailable", True, 3)
    client, calls, _ = client_with([http_error(422)])
    with pytest.raises(ProviderError) as error:
        asyncio.run(client.fetch(1, 1, utc(2020, 1, 1), utc(2020, 2, 1)))
    assert (error.value.code, error.value.retryable, len(calls)) == ("provider_rejected", False, 1)
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("payload,code", [(b"not json", "invalid_response"), (b'{"weather": {}}', "invalid_response"),
                                          (b"x" * 101, "response_too_large")])
def test_malformed_or_oversized_responses_are_rejected(payload, code):
    client, _, _ = client_with([payload], max_bytes=100, max_retries=0)
    with pytest.raises(ProviderError) as error:
        asyncio.run(client.fetch(1, 1, utc(2020, 1, 1), utc(2020, 2, 1)))
    assert error.value.code == code


# ----- configuration -----

def test_configuration_defaults_and_production_guards():
    current = settings()
    assert current.archive_start == date(2010, 1, 1)
    assert current.allowed_services == frozenset({"farm-service"})
    assert current.provider_base_url == "https://api.brightsky.dev"
    base = {"APP_ENV": "production", "ANALYSIS_DATABASE_URL": "postgresql://x", "INTERNAL_AUTH_SECRET": "p" * 40}
    assert Settings.from_env(base).app_env == "production"
    for override in ({"INTERNAL_AUTH_SECRET": "local-development-only-internal-auth-secret-change-me"},
                     {"INTERNAL_AUTH_SECRET": ""}, {"WEATHER_PROVIDER_BASE_URL": "http://api.brightsky.dev"},
                     {"WEATHER_ARCHIVE_START": "2009-12"}, {"WEATHER_ARCHIVE_START": "2010"},
                     {"ANALYSIS_DATABASE_URL": ""}, {"WEATHER_JOB_MAX_ATTEMPTS": "0"}):
        with pytest.raises(ConfigError):
            Settings.from_env({**base, **override})
