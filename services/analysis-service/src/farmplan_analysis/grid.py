"""Fixed WGS84 grids used to deduplicate provider lookups.

Coordinates are EPSG:4326 decimal degrees, passed as explicit latitude/longitude values
(no axis-order guessing). The grid has 0.25° cells (about 28 km north-south and 17 km
east-west at 52°N), comparable to common climate reanalysis grids. Monthly climate
aggregates vary little inside such a cell, and the DWD station network that Bright Sky
draws from is coarser than the grid, so Farms in the same cell share one archive.

Hardiness zones use a finer 0.01° grid (about 1.1 km x 0.7 km at 52°N): zones follow
local relief, and Fields of one Farm usually fall into one or a few such cells.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

STEPS_PER_DEGREE = 4
GRID_DEGREES = 1 / STEPS_PER_DEGREE
HARDINESS_STEPS_PER_DEGREE = 100


class InvalidCoordinate(ValueError):
    pass


@dataclass(frozen=True)
class Cell:
    cell_id: str
    lat_index: int
    lon_index: int
    center_lat: float
    center_lon: float
    grid_degrees: float = GRID_DEGREES


def validate(latitude, longitude) -> tuple[float, float]:
    for value in (latitude, longitude):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise InvalidCoordinate("coordinates must be finite numbers")
    if not -90 < latitude < 90 or not -180 <= longitude <= 180:
        raise InvalidCoordinate("coordinates out of range")
    return float(latitude), float(longitude)


def cell_for(latitude, longitude, steps_per_degree: int = STEPS_PER_DEGREE) -> Cell:
    latitude, longitude = validate(latitude, longitude)
    size = 1 / steps_per_degree
    lat_index = min(int(math.floor((latitude + 90) * steps_per_degree)), 180 * steps_per_degree - 1)
    # Longitude 180 and -180 are the same meridian; map both to the first cell.
    lon_index = int(math.floor((longitude + 180) * steps_per_degree)) % (360 * steps_per_degree)
    return Cell(
        cell_id=f"grid{size:g}:{lat_index}:{lon_index}",
        lat_index=lat_index,
        lon_index=lon_index,
        # Rounded so the provider query string is stable for a cell.
        center_lat=round(-90 + (lat_index + 0.5) * size, 6),
        center_lon=round(-180 + (lon_index + 0.5) * size, 6),
        grid_degrees=size,
    )


def hardiness_cell_for(latitude, longitude) -> Cell:
    return cell_for(latitude, longitude, HARDINESS_STEPS_PER_DEGREE)
