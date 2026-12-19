"""Cloud and fog forecasts over an area, for the map's layers.

``GET /api/v1/forecast/field`` answers with one grid per forecast hour: total
cloud cover, visibility and the fog index the routes are scored with, so that
the map and the routes classify fog alike. Values are those of one place in each
grid square at its own valid time; nothing is interpolated or invented here, and
a square without a forecast is ``null``.

The map never downloads anything. Every place asked for counts against the
weather service's quota, and an area has far more of them than a road. A square
shows the forecast already stored for a place within it, the closest to its middle;
route searches bring those in, so the layers follow the searched corridors.
The grid is coarser than the one routes use, and its step grows with the area
(``STEPS``) so that one answer never has more than ``MAX_CELLS`` squares.
"""

import math
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime

from .forecast import FogPrediction, PredictionQuery
from .schemas import Coordinate

STEPS = (0.25, 0.5, 1.0, 2.0)  # degrees
MAX_CELLS = 400
MAX_HOURS = 48
TIMEOUT_S = 12.0
# Fog classes by index (0 to 100): the least index of each. The same limits the
# route planner draws stretches of road with. Display choices, not accident risks.
CLASSES = (("none", 0.0), ("light", 5.0), ("moderate", 100 / 3), ("dense", 200 / 3))

router = APIRouter(prefix="/api/v1", tags=["forecast"])


class FieldSource:
    """Providers for each grid step, made when first needed."""

    def __init__(self, make_provider: Callable[[float], object], index_of: Callable[[FogPrediction], float | None]):
        self.make_provider, self.index_of = make_provider, index_of
        self._providers: dict[float, object] = {}
        self._lock = threading.Lock()

    def provider(self, step: float):
        with self._lock:
            if step not in self._providers:
                self._providers[step] = self.make_provider(step)
            return self._providers[step]


_source: FieldSource | None = None


def configure(source: FieldSource | None) -> None:
    global _source
    _source = source


def choose_grid(south: float, west: float, north: float, east: float) -> tuple[float, int, int, int, int]:
    """``(step, first row, first column, rows, columns)`` of the finest grid that fits."""
    for step in STEPS:
        i, j = math.floor(south / step), math.floor(west / step)
        rows, columns = math.ceil(north / step) - i, math.ceil(east / step) - j
        if rows * columns <= MAX_CELLS:
            return step, i, j, max(rows, 1), max(columns, 1)
    raise ValueError(f"the area is too large; ask for less than {MAX_CELLS} squares of {STEPS[-1]:g} degrees")


def field(source: FieldSource, bounds: tuple[float, float, float, float], start: datetime, end: datetime) -> dict:
    step, i0, j0, rows, columns = choose_grid(*bounds)
    first = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hours = math.ceil((end - first).total_seconds() / 3600) + 1
    if hours > MAX_HOURS:
        raise ValueError(f"ask for at most {MAX_HOURS} hours")
    times = [first + timedelta(hours=h) for h in range(hours)]
    provider = source.provider(step)
    covered = provider.coverage()
    valid = [t for t in times if covered[0] <= t <= covered[1]]
    centres = [Coordinate((i + 0.5) * step, (j + 0.5) * step)
               for i in range(i0, i0 + rows) for j in range(j0, j0 + columns)]
    frames, known = [], 0
    if valid:
        provider.prefetch(centres, valid[0], valid[-1], timeout_s=TIMEOUT_S)
    answers = iter(provider.predict_batch([PredictionQuery(*c, t) for t in valid for c in centres]) if valid else ())
    for t in valid:
        frame = [next(answers) for _ in centres]
        # A query gets the nearest hour there is; another hour's weather is not this one's.
        frame = [p if p.valid_time == t else None for p in frame]
        clouds = [None if p is None or p.cloud_cover_percent is None else round(p.cloud_cover_percent) for p in frame]
        seen = [None if p is None or p.status != "ok" or p.visibility_m is None else round(p.visibility_m)
                for p in frame]
        index = [None if p is None else source.index_of(p) for p in frame]
        known += sum(x is not None for x in index)
        frames.append({"valid_time": t.isoformat(), "cloud_cover_percent": clouds, "visibility_m": seen,
                       "fog_index": [None if x is None else round(x, 1) for x in index]})
    fresh = provider.freshness(centres, valid[0], valid[-1]) if valid else None
    share = known / (len(times) * len(centres))
    return {
        "status": "ok" if share == 1 else "partial" if any(
            x is not None for f in frames for x in (*f["cloud_cover_percent"], *f["fog_index"])) else "unavailable",
        "synthetic": bool(getattr(provider, "synthetic", False)),
        "provider": provider.source, "weather_model": provider.model,
        "retrieved_at": fresh["retrieved_at"].isoformat() if fresh and fresh["retrieved_at"] else None,
        "age_s": None if not fresh or fresh["age_s"] is None else round(fresh["age_s"]),
        "model_run": fresh["model_run"].isoformat() if fresh and fresh.get("model_run") else None,
        "stale": bool(fresh and fresh["stale"]),
        "valid_from": covered[0].isoformat(), "valid_to": covered[1].isoformat(),
        "fog_coverage": round(share, 3),
        # Row 0 is the southernmost, column 0 the westernmost; values run along rows.
        "grid": {"south": round(i0 * step, 6), "west": round(j0 * step, 6), "step_deg": step,
                 "rows": rows, "columns": columns},
        "classes": [{"level": level, "from_index": round(least, 1)} for level, least in CLASSES],
        "frames": frames,
    }


@router.get("/forecast/field")
def forecast_field(
    south: float = Query(ge=-85, le=85), west: float = Query(ge=-180, le=180),
    north: float = Query(ge=-85, le=85), east: float = Query(ge=-180, le=180),
    start: AwareDatetime = Query(), end: AwareDatetime = Query(),
):
    """Hourly cloud cover and fog over an area, from the forecast routes are scored with."""
    if _source is None:
        raise HTTPException(503, {"code": "no_forecast_model", "message": "this server has no area forecast"})
    if north <= south or east <= west or end < start:
        raise HTTPException(422, {"code": "invalid_request", "message": "the area or the period is empty"})
    try:
        return field(_source, (south, west, north, east), start, end)
    except ValueError as error:
        raise HTTPException(422, {"code": "invalid_request", "message": str(error)}) from error
