"""Aggregate hourly Bright Sky records (DWD units) into UTC calendar-month statistics.

Input units (`units=dwd`): temperature/dew point °C, precipitation mm, sunshine minutes,
solar kWh/m², pressure hPa, humidity/cloud cover %, wind km/h, directions degrees.

Daily statistics (frost days, growing degree days, daily precipitation) only use UTC days
with at least `MIN_HOURS_PER_DAY` observations of the variable, so gaps do not produce
fake extremes. Monthly sums use all available hours; the per-variable `coverage` counts
let consumers judge completeness. Forecast records are never archived.
"""
from __future__ import annotations

import calendar
import math
from collections import defaultdict
from datetime import UTC, date, datetime

MIN_HOURS_PER_DAY = 20
VARIABLES = (
    "temperature", "precipitation", "sunshine", "solar", "relative_humidity", "dew_point",
    "pressure_msl", "cloud_cover", "wind_speed", "wind_gust_speed", "wind_direction",
)
ARCHIVED_OBSERVATION_TYPES = frozenset({"historical", "recent", "current", "synop"})


def month_start(value: date) -> date:
    return date(value.year, value.month, 1)


def add_months(value: date, months: int) -> date:
    index = value.year * 12 + value.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def hours_in_month(month: date) -> int:
    return calendar.monthrange(month.year, month.month)[1] * 24


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _round(value, digits=2):
    return None if value is None else round(value, digits)


def _mean(values):
    return sum(values) / len(values) if values else None


def _prevailing_direction(pairs):
    """Speed-weighted vector mean of meteorological wind directions."""
    x = sum(speed * math.sin(math.radians(direction)) for speed, direction in pairs)
    y = sum(speed * math.cos(math.radians(direction)) for speed, direction in pairs)
    if not pairs or math.hypot(x, y) < 1e-9:
        return None
    return round(math.degrees(math.atan2(x, y)) % 360, 1)


def aggregate_months(payload: dict, first_month: date, end_month: date) -> dict[date, dict]:
    """Return statistics for every month in [first_month, end_month) that has records."""
    sources = {}
    for source in payload.get("sources") or []:
        if isinstance(source, dict) and isinstance(source.get("id"), int):
            sources[source["id"]] = source
    months: dict[date, dict[datetime, dict]] = defaultdict(dict)
    for record in payload.get("weather") or []:
        if not isinstance(record, dict) or not isinstance(record.get("timestamp"), str):
            continue
        source = sources.get(record.get("source_id"))
        if source is None or source.get("observation_type") not in ARCHIVED_OBSERVATION_TYPES:
            continue
        try:
            timestamp = datetime.fromisoformat(record["timestamp"])
        except ValueError:
            continue
        if timestamp.tzinfo is None:
            continue
        timestamp = timestamp.astimezone(UTC)
        month = date(timestamp.year, timestamp.month, 1)
        if not first_month <= month < end_month:
            continue
        # First record per hour wins (the provider orders by source priority).
        months[month].setdefault(timestamp, dict(record, _source=source))
    return {month: _month_stats(month, hours) for month, hours in sorted(months.items())}


def _month_stats(month: date, hours: dict[datetime, dict]) -> dict:
    values = {name: [] for name in VARIABLES}
    daily = {name: defaultdict(list) for name in ("temperature", "precipitation")}
    wind_pairs = []
    stations, distances = set(), []
    for timestamp, record in sorted(hours.items()):
        used = False
        for name in VARIABLES:
            value = _number(record.get(name))
            if value is not None:
                values[name].append(value)
                used = True
                if name in daily:
                    daily[name][timestamp.date()].append(value)
        speed, direction = _number(record.get("wind_speed")), _number(record.get("wind_direction"))
        if speed is not None and direction is not None and speed > 0:
            wind_pairs.append((speed, direction))
        if used:
            source = record["_source"]
            if isinstance(source.get("dwd_station_id"), str):
                stations.add(source["dwd_station_id"])
            distance = _number(source.get("distance"))
            if distance is not None:
                distances.append(distance)

    temperature = values["temperature"]
    full_days = [day for day in daily["temperature"].values() if len(day) >= MIN_HOURS_PER_DAY]
    day_min = [min(day) for day in full_days]
    day_max = [max(day) for day in full_days]
    day_mean = [sum(day) / len(day) for day in full_days]
    rain_days = [sum(day) for day in daily["precipitation"].values() if len(day) >= MIN_HOURS_PER_DAY]

    def total(name, scale=1.0, digits=2):
        return _round(sum(values[name]) * scale, digits) if values[name] else None

    return {
        "month": month,
        "hours_in_month": hours_in_month(month),
        "coverage": {name: len(values[name]) for name in VARIABLES},
        "temperature_mean_c": _round(_mean(temperature)),
        "temperature_min_c": _round(min(temperature)) if temperature else None,
        "temperature_max_c": _round(max(temperature)) if temperature else None,
        "daily_min_mean_c": _round(_mean(day_min)),
        "daily_max_mean_c": _round(_mean(day_max)),
        "temperature_days": len(full_days),
        "frost_days": sum(value < 0 for value in day_min),
        "ice_days": sum(value < 0 for value in day_max),
        "summer_days": sum(value >= 25 for value in day_max),
        "hot_days": sum(value >= 30 for value in day_max),
        "growing_degree_days_base5": _round(sum(max(0.0, m - 5) for m in day_mean), 1) if full_days else None,
        "growing_degree_days_base10": _round(sum(max(0.0, m - 10) for m in day_mean), 1) if full_days else None,
        "precipitation_mm": total("precipitation", digits=1),
        "precipitation_days": sum(value >= 1.0 for value in rain_days),
        "precipitation_max_day_mm": _round(max(rain_days), 1) if rain_days else None,
        "sunshine_hours": total("sunshine", 1 / 60, 1),
        "solar_kwh_m2": total("solar", digits=2),
        "relative_humidity_mean_pct": _round(_mean(values["relative_humidity"]), 1),
        "dew_point_mean_c": _round(_mean(values["dew_point"])),
        "pressure_msl_mean_hpa": _round(_mean(values["pressure_msl"]), 1),
        "cloud_cover_mean_pct": _round(_mean(values["cloud_cover"]), 1),
        "wind_speed_mean_kmh": _round(_mean(values["wind_speed"]), 1),
        "wind_gust_max_kmh": _round(max(values["wind_gust_speed"]), 1) if values["wind_gust_speed"] else None,
        "wind_direction_prevailing_deg": _prevailing_direction(wind_pairs),
        "dwd_station_ids": sorted(stations),
        "max_station_distance_m": max(distances) if distances else None,
    }
