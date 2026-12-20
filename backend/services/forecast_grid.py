"""The grid of the weather model behind the forecast.

Over India, Open-Meteo's ``best_match`` takes visibility, humidity, wind and
cloud from ECMWF's IFS HRES on its own grid, "O1280": 2,560 rows about 0.0703
degrees (8 km) apart, each with its own number of points, about 0.10 degrees
apart at 28 degrees north. The service answers any coordinate with the values
of one of these points, so two coordinates with the same point have the same
forecast. Asking for both would pay twice for it.

``nearest`` follows the service's own rule (``GaussianGrid.findPointXY``), with
one difference it cannot know about: the service may prefer a neighbouring
point whose height suits the place better, in hills and on coasts. Answers say
which point they came from, and the store files them there.
"""

import math
from typing import NamedTuple

HALF = 1280                    # rows on each side of the equator
ROWS = 2 * HALF
ROW_DEG = 180 / (ROWS + 0.5)


class GridPoint(NamedTuple):
    row: int     # 0 is the northernmost
    column: int  # eastwards from Greenwich


def columns(row: int) -> int:
    return 20 + 4 * (row if row < HALF else ROWS - 1 - row)


def position(point: GridPoint) -> tuple[float, float]:
    lon = point.column * 360 / columns(point.row)
    return (HALF - point.row - 0.5) * ROW_DEG, lon - 360 if lon >= 180 else lon


def nearest(lat: float, lon: float) -> GridPoint:
    """The point closest to a coordinate, counting a degree alike both ways as the service does."""
    upper = max(0, min(ROWS - 2, int(HALF - 1 - (lat - ROW_DEG / 2) / ROW_DEG)))
    best = None
    for row in (upper, upper + 1):
        step = 360 / columns(row)
        column = math.floor(lon / step + 0.5)
        away = ((HALF - row - 0.5) * ROW_DEG - lat) ** 2 + (column * step - lon) ** 2
        if best is None or away < best[0]:
            best = away, GridPoint(row, column % columns(row))
    return best[1]


def rows_between(south: float, north: float) -> tuple[int, int]:
    """First and last row with a latitude in [south, north]; first > last if there is none."""
    return math.ceil(HALF - 0.5 - north / ROW_DEG), math.floor(HALF - 0.5 - south / ROW_DEG)
