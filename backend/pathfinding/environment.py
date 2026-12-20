"""The Open-Meteo fog forecast, adapted to the routing contracts.

This is the only routing module that knows the weather services. The engine
never imports it: ``main.py`` calls ``register_open_meteo`` and the model is
then selected by name like any other (``exposure.model = "open_meteo"``).

One long-lived ``OpenMeteoPredictionProvider`` serves every request. It keeps
hourly forecasts per grid cell, downloads a whole corridor in a few batched
requests before the search starts, and is never asked to go to the network
for one road. Each request reads it through its own
``PredictionExposureEvaluator``, which also supplies the visibility behind
``VisibilityTravelTime``: exposure and speeds see the same forecast, taken at
the time the vehicle is expected there.

Exposure. Two published indices of the fog team (``services.graph_fog_scoring``),
both heuristic and neither a probability:

``visibility`` (default)
    the visibility-risk index: 0 at 10 km or more, 100 at 200 m or less;
``combined``
    45% fog favourability + 55% visibility risk, blended with satellite fog
    evidence when there is any. Calm, dry, clear air already scores about 11,
    because favourability never drops below about 20-25 in light wind, so
    this one reports some "fog" on a clear day.

Exposure of a stretch is index / 100 x seconds driven. Units contain
"fog-seconds" because the index, like the synthetic intensity, has the fixed
range 0 to 1; clients may therefore compare it between trips.
"""

import asyncio
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, NamedTuple, Sequence

import httpx

from services.graph_fog_scoring import score_weather_record, visibility_risk_index
from services.weather_api import MAX_STALE_S, Problem, fetch_forecast_for_coordinates, stored_forecast_for_coordinates

from .forecast import FogPrediction, PredictionQuery
from .prediction import PredictionExposureEvaluator
from .visibility import fog_probability_severity
from .visibility import severity as fog_severity
from .travel_time import speed_hook_from_env

log = logging.getLogger(__name__)

MODEL_NAME = "open_meteo"
HOUR = 3600
DAY = 86_400
SLOT_S = 1800.0        # half hours, so that every slot lies within one nearest hour
# Forecast cell-days kept in memory (24 predictions of about 0.4 KB each, plus
# index): 10,000 is about 120 MB, room for some 15 long trips. Over the limit the
# cache starts again. Configurable for larger servers.
MAX_CACHED_CELL_DAYS = int(os.environ.get("FOGROUTE_FORECAST_CACHE_CELL_DAYS", "10000"))
MAX_FORECAST_CELLS = 500  # places asked about per request; Open-Meteo allows 600 a minute


def _parse_utc(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _satellite_dict(sample) -> dict | None:
    if sample is None or isinstance(sample, dict):
        return sample
    fields = ("latitude", "longitude", "source", "data_type", "brightness_temperature_k",
              "brightness_temperature_difference_k", "fog_indicator", "fog_flag", "cloud_mask", "quality_flag",
              "quality", "synthetic")  # not its provenance, which names server files
    return {name: getattr(sample, name) for name in fields if getattr(sample, name, None) is not None}


class _CellDay(NamedTuple):
    """What is known about the forecast of one cell and UTC day."""
    expires: float                 # seconds since 1970; ask again after this
    downloaded: float              # the same, of the forecast in hand (-inf: none)
    retrieved_at: datetime | None  # the same on the wall clock
    stale: bool                    # past its time, but asking for a newer one failed
    run: datetime | None = None    # start of the weather model's run, if known
    problem: Problem | None = None  # why it is old or missing


_NOTHING = _CellDay(-math.inf, -math.inf, None, False)


class OpenMeteoPredictionProvider:
    """Thread-safe hourly forecast grid, downloaded by cell and UTC day.

    ``cell_deg`` is the grid step; the weather model's own grid over Northern India
    is about 0.07 by 0.10 degrees, so finer cells mostly repeat values, and coarser
    ones would miss some (each grid point counts as one call). A query gets the
    forecast hour nearest to it, unchanged: nothing is interpolated, and ``valid_time`` is
    the hour it came from. Missing data gives status ``unavailable``.

    This is the fast layer in memory. Under it the weather client keeps every
    download on disk, for all processes, until the weather model has run again
    (``services.weather_api``). ``ttl_s`` is how long this layer goes without
    asking the client, which mostly costs nothing. A failure is remembered for
    ``retry_s`` so that queued requests do not each wait for a dead service;
    meanwhile a forecast up to ``MAX_STALE_S`` old still serves. ``freshness``
    reports it as stale, and ``problem`` says why it is old or missing.

    ``stored_only``: never download; a cell gets the stored forecast nearest to its
    middle within the cell, or nothing.

    Requests that need the same cells share one download; others do not wait
    for it. A download stops when its request is cancelled or out of time.

    ``satellite_provider`` (optional) is an observation at one moment. It only
    touches forecast hours within ``satellite_max_age_s`` of that moment. A
    test fixture makes the whole provider ``synthetic``.
    """

    source = "open-meteo"
    model = "best_match"  # Open-Meteo's own choice of weather models per place
    interruptible = True  # ``prefetch`` takes ``stop`` and ``timeout_s``

    def __init__(self, *, cell_deg: float = 0.1, horizon_days: int = 7, satellite_provider=None,
                 satellite_max_age_s: float = HOUR, ttl_s: float = 900.0, retry_s: float = 60.0,
                 timeout_s: float = 15.0, stored_only: bool = False,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        if cell_deg <= 0 or timeout_s <= 0 or not 1 <= horizon_days <= 16:
            raise ValueError("need a positive cell_deg and timeout_s, and horizon_days in 1..16")
        self.cell_deg, self.horizon_days = cell_deg, horizon_days
        self.satellite_provider, self.satellite_max_age_s = satellite_provider, satellite_max_age_s
        self.ttl_s, self.retry_s, self.timeout_s = ttl_s, retry_s, timeout_s
        self.stored_only, self._now = stored_only, now
        self._hours: dict[tuple[int, int, int], FogPrediction] = {}  # (i, j, hour since 1970)
        self._days: dict[tuple[int, int, int], _CellDay] = {}  # (i, j, day since 1970)
        self._lock = threading.Lock()        # guards the dicts, sets and stats; held briefly
        self._arrived = threading.Condition(self._lock)
        self._underway: set[tuple[int, int, int]] = set()  # cell days being downloaded
        self._active: dict[tuple[int, int], float] = {}  # cell -> last asked of, wall clock seconds
        self.stats = {"fetch_calls": 0, "requested_points": 0, "forecast_records": 0, "failures": 0,
                      "cache_hits": 0, "cache_misses": 0, "unavailable_points": 0}

    @property
    def synthetic(self) -> bool:
        return bool(getattr(self.satellite_provider, "synthetic", False))

    def coverage(self) -> tuple[datetime, datetime]:
        today = self._now().astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        return today, today + timedelta(days=self.horizon_days)

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return math.floor(lat / self.cell_deg), math.floor(lon / self.cell_deg)

    @staticmethod
    def _hour(when: datetime) -> int:
        return math.floor((when.timestamp() + HOUR / 2) / HOUR)

    def _missing(self, cells, days) -> set[tuple[int, int, int]]:
        now = time.time()  # not monotonic: that clock stands still while a laptop sleeps
        return {(i, j, d) for i, j in cells for d in days if self._days.get((i, j, d), _NOTHING).expires <= now}

    def _ensure(self, cells, first_hour: int, last_hour: int, stop: Callable[[], bool] = lambda: False,
                timeout_s: float = math.inf) -> None:
        """Make every hour in the range known (or known to be unavailable) for ``cells``."""
        days = range(first_hour * HOUR // DAY, last_hour * HOUR // DAY + 1)
        deadline = time.monotonic() + min(timeout_s, 2 * self.timeout_s)
        asked: set = set()  # with ttl 0 nothing stays known: ask once, not for ever
        while True:
            with self._lock:
                missing = self._missing(cells, days) - asked
                mine = missing - self._underway
                if not mine:
                    if not missing or stop() or time.monotonic() >= deadline:
                        return
                    asked |= missing  # somebody else's download answers these
                    while missing & self._underway and not stop() and time.monotonic() < deadline:
                        self._arrived.wait(0.1)
                    # One that was cancelled left them unknown.
                    asked -= {k for k in missing if k not in self._days}
                    continue
                self._underway |= mine
            try:
                self._download(sorted(mine), stop, deadline - time.monotonic())
            finally:
                with self._lock:
                    self._underway -= mine
                    self._arrived.notify_all()
            if stop():
                return
            asked |= mine

    def _download(self, missing, stop, timeout_s: float) -> None:
        cells = sorted({(i, j) for i, j, _ in missing})
        days = sorted({d for _, _, d in missing})
        points = [{"lat": round((i + 0.5) * self.cell_deg, 6), "lon": round((j + 0.5) * self.cell_deg, 6)}
                  for i, j in cells]
        start = datetime.fromtimestamp(days[0] * DAY, timezone.utc)
        end = datetime.fromtimestamp((days[-1] + 1) * DAY - HOUR, timezone.utc)
        limit = min(self.timeout_s, max(timeout_s, 0.0))

        async def fetch():
            task = asyncio.ensure_future(
                stored_forecast_for_coordinates(points, start, end, self.cell_deg / 2) if self.stored_only
                else fetch_forecast_for_coordinates(points, start, end))
            ends = time.monotonic() + limit
            while not task.done():
                await asyncio.wait({task}, timeout=min(0.1, max(0.0, ends - time.monotonic())))
                if not task.done() and (stop() or time.monotonic() >= ends):
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    if stop():
                        return None
                    raise TimeoutError(f"no answer within {limit:.0f} s")
            return task.result()

        problem = None
        try:
            records, ok = asyncio.run(fetch()), True
            problem = getattr(records, "problem", None)
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as error:
            # An outage means unknown fog, never a crash or clear roads.
            log.warning("Open-Meteo forecast unavailable: %s: %s", type(error).__name__, error)
            records, ok = [], False
            problem = getattr(error, "problem", None) or Problem("service_unavailable", None)
        if records is None:
            return  # cancelled: says nothing about the service
        now, hours, got = time.time(), {}, {}
        for record in records:
            prediction = self._prediction(record)
            cell, hour = self._cell(record["latitude"], record["longitude"]), self._hour(prediction.valid_time)
            hours[(*cell, hour)] = prediction
            key = (*cell, hour * HOUR // DAY)
            # All hours of a cell come from one download. The spare hour before and
            # after the period says nothing about the rest of those days.
            if key not in got and days[0] <= key[2] <= days[-1]:
                stale, retrieved = bool(record.get("stale")), self._now()
                if record.get("retrieved_at"):
                    retrieved = _parse_utc(record["retrieved_at"])
                age_s = max(0.0, (self._now() - retrieved).total_seconds())
                got[key] = _CellDay(now + (self.retry_s if stale else self.ttl_s), now - age_s, retrieved, stale,
                                    _parse_utc(record["model_run"]) if record.get("model_run") else None,
                                    problem if stale else None)
        with self._lock:
            self.stats["fetch_calls"] += 1
            self.stats["requested_points"] += len(points)
            self.stats["forecast_records"] += len(records)
            self.stats["failures"] += not ok
            if len(self._days) + len(cells) * len(days) > MAX_CACHED_CELL_DAYS:
                self._days.clear()
                self._hours.clear()
            for i, j, d in {(i, j, d) for i, j in cells for d in range(days[0], days[-1] + 1)} - got.keys():
                if problem is None:  # asked and answered: there is no forecast
                    self._forget(i, j, d)
                    self._days[i, j, d] = _NOTHING._replace(expires=now + self.ttl_s)
                elif (i, j, d) in missing:  # keep using a recent forecast, marked stale; forget an old one
                    last = self._days.get((i, j, d), _NOTHING)
                    if now - last.downloaded > MAX_STALE_S:
                        self._forget(i, j, d)
                        last = _NOTHING
                    self._days[i, j, d] = last._replace(expires=now + self.retry_s, problem=problem,
                                                        stale=last.retrieved_at is not None)
            self._days.update(got)
            self._hours.update(hours)

    def _forget(self, i: int, j: int, day: int) -> None:
        for hour in range(day * 24, (day + 1) * 24):
            self._hours.pop((i, j, hour), None)

    def freshness(self, points, start: datetime, end: datetime) -> dict:
        """How old the forecast for these places and times is: the oldest part counts."""
        cells = {self._cell(p.lat, p.lon) for p in points}
        days = range(self._hour(start) * HOUR // DAY, self._hour(end) * HOUR // DAY + 1)
        with self._lock:
            parts = [self._days.get((i, j, d), _NOTHING) for i, j in cells for d in days]
        retrieved = min((p.retrieved_at for p in parts if p.retrieved_at is not None), default=None)
        problems = [p.problem for p in parts if p.problem is not None]
        return {"provider": self.source, "weather_model": self.model, "retrieved_at": retrieved,
                "model_run": min((p.run for p in parts if p.run is not None), default=None),
                "age_s": None if retrieved is None else max(0.0, (self._now() - retrieved).total_seconds()),
                "stale": any(p.stale for p in parts),
                "missing_share": sum(p.retrieved_at is None for p in parts) / len(parts) if parts else 0.0,
                "problem": max(problems, key=lambda p: p.retry_at or 0.0, default=None)}

    def _prediction(self, record: dict) -> FogPrediction:
        valid = _parse_utc(record["valid_time"])
        satellite = None
        if self.satellite_provider is not None:
            seen = self.satellite_provider.valid_time
            if abs((valid - seen).total_seconds()) <= self.satellite_max_age_s:
                satellite = _satellite_dict(self.satellite_provider.sample(record["latitude"], record["longitude"]))
        if satellite is not None:
            record = {**record, "satellite_features": satellite, "satellite_source": satellite.get("source"),
                      "satellite_fog_indicator": satellite.get("fog_indicator")}
        risk = score_weather_record(record)["combined_road_risk_score"]
        visibility = record.get("visibility_m")
        if visibility_risk_index(visibility) is None:
            visibility = None  # absent, negative or not a number
        known = risk is not None or visibility is not None
        clouds = record.get("cloud_cover_percent")
        if not isinstance(clouds, (int, float)) or not 0 <= clouds <= 100:
            clouds = None
        # No confidence: nothing here measures one.
        return FogPrediction(valid, self.source, risk_score=risk,
                             visibility_m=None if visibility is None else float(visibility),
                             satellite_features=satellite, status="ok" if known else "unavailable",
                             coverage="forecast", cloud_cover_percent=clouds)

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        if not queries:
            return []
        keys = [(*self._cell(q.lat, q.lon), self._hour(q.time)) for q in queries]
        now = time.time()
        with self._lock:
            known = sum(k in self._hours for k in keys)
            self.stats["cache_hits"] += known
            self.stats["cache_misses"] += len(keys) - known
            for k in keys:
                self._active[k[:2]] = now
        self._ensure(sorted({k[:2] for k in keys}), min(k[2] for k in keys), max(k[2] for k in keys))
        with self._lock:
            answers = [self._hours.get(k) for k in keys]
            self.stats["unavailable_points"] += sum(a is None or a.status != "ok" for a in answers)
        return [a if a is not None else FogPrediction(q.time, self.source, status="unavailable")
                for a, q in zip(answers, queries)]

    def prefetch(self, points, start: datetime, end: datetime, *, stop: Callable[[], bool] = lambda: False,
                 timeout_s: float = math.inf) -> None:
        """Download every cell holding one of ``points`` for [start, end] at once.

        Gives up once ``stop()`` is true or after ``timeout_s``."""
        if end < start:
            raise ValueError("prefetch end precedes start")
        self.prefetch_cells({self._cell(p.lat, p.lon) for p in points}, start, end, stop=stop, timeout_s=timeout_s)

    def prefetch_cells(self, cells, start: datetime, end: datetime, *, stop: Callable[[], bool] = lambda: False,
                       timeout_s: float = math.inf, mark_active: bool = True) -> None:
        """Like ``prefetch``, but for lattice cells already known rather than points.

        Used directly by the background refresher, which tracks active cells
        itself; shares ``_ensure`` with every other caller, so a cell already
        fresh or already being downloaded by a live request is never asked for
        twice. ``mark_active=False`` lets a refresh read cells without resetting
        their own activity clock (it should not keep a cell alive forever)."""
        cells = sorted(set(cells))
        if mark_active:
            now = time.time()
            with self._lock:
                for c in cells:
                    self._active[c] = now
        if not cells:
            return
        self._ensure(cells, self._hour(start), self._hour(end), stop, timeout_s)

    def active_cells(self, within_s: float, limit: int | None = None) -> list[tuple[int, int]]:
        """Lattice cells a real query has touched in the last ``within_s`` seconds.

        ``limit`` caps how many are returned, keeping the most recently
        touched ones first -- so a caller with a quota or batch-size ceiling
        (e.g. the background refresher) degrades to refreshing the busiest
        cells rather than failing the whole batch or starving live requests."""
        cutoff = time.time() - within_s
        with self._lock:
            recent = [(c, seen) for c, seen in self._active.items() if seen >= cutoff]
        if limit is not None and len(recent) > limit:
            recent.sort(key=lambda item: item[1], reverse=True)
            recent = recent[:limit]
        return [c for c, _ in recent]

    def forget_inactive(self, within_s: float) -> int:
        """Drop activity tracking for cells untouched in the last ``within_s``
        seconds, so the background refresher stops spending quota on them.
        Returns how many were forgotten."""
        cutoff = time.time() - within_s
        with self._lock:
            stale = [c for c, seen in self._active.items() if seen < cutoff]
            for c in stale:
                del self._active[c]
        return len(stale)


# --- exposure: the fog team's indices as additive costs ---

def visibility_fog_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    risk = visibility_risk_index(prediction.visibility_m) if prediction.status == "ok" else None
    return None if risk is None else risk / 100.0 * seconds


def combined_fog_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    if prediction.status != "ok" or prediction.risk_score is None:
        return None
    return prediction.risk_score / 100.0 * seconds


def severity_risk_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    """Fog-risk seconds (``pathfinding.visibility``): severity of the predicted
    visibility times seconds driven. Zero at 1 km and beyond. A station-model
    answer (P(visibility < 1 km), no figure) counts as that chance of shallow fog."""
    if prediction.status != "ok":
        return None
    rate = fog_severity(prediction.visibility_m)
    if rate is None and prediction.coverage == "model_prediction" and prediction.risk_score is not None:
        rate = fog_probability_severity(prediction.risk_score / 100.0)
    return None if rate is None else rate * seconds


SEVERITY_UNITS = "fog-risk seconds (visibility severity)"

EXPOSURE_FORMULAS = {
    "severity": (severity_risk_seconds, SEVERITY_UNITS),
    "visibility": (visibility_fog_seconds, "heuristic fog-seconds (visibility index)"),
    "combined": (combined_fog_seconds, "heuristic fog-seconds (combined weather index)"),
}
# Formulas whose units are seconds of driving: the objective prices them on
# the same scale as travel time (see ``costs``).
TIME_UNIT_FORMULAS = frozenset({"severity"})
DEFAULT_FORMULA = "severity"


def forecast_exposure(provider: OpenMeteoPredictionProvider, formula: str = DEFAULT_FORMULA) -> PredictionExposureEvaluator:
    """A request's view of ``provider``, on the provider's own grid."""
    exposure_of, units = EXPOSURE_FORMULAS[formula]
    evaluator = PredictionExposureEvaluator(provider, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=1_000.0, cell_deg=provider.cell_deg, slot_s=SLOT_S,
                                            block_cells=1, block_slots=1, max_cells=MAX_FORECAST_CELLS)
    evaluator.suggested_resolution_s = SLOT_S / 6  # arrivals minutes apart meet the same hourly forecast
    evaluator.time_units = formula in TIME_UNIT_FORMULAS
    return evaluator


# --- configuration and registration ---

def satellite_from_env(environ=os.environ):
    """The configured INSAT product, or the JSON test fixture, or ``None``.

    EXPERIMENTAL / deferred (Phase 2): the adapter this wires up has never
    been validated against a real MOSDAC product -- see
    data_pipeline/satellite/insat.py's module docstring. Requires
    ``FOGROUTE_ENABLE_SATELLITE=1`` in addition to an HDF/FIXTURE path, so a
    leftover or accidentally-set path alone can never silently activate it.
    Even when active, ``services.graph_fog_scoring.ScoringConfig.satellite_fog_weight``
    defaults to 0.0, so the signal still has zero effect on risk/routing
    unless a caller also explicitly opts in to a nonzero weight."""
    if environ.get("FOGROUTE_ENABLE_SATELLITE", "").strip().lower() not in ("1", "true", "yes", "on"):
        return None
    from data_pipeline.satellite.insat import InsatHdfProduct, InsatJsonFixture

    def text(name, default=""):
        return environ.get(f"FOGROUTE_INSAT_{name}", default).strip()

    def codes(name):
        return [int(value) for value in text(name).split(",") if value.strip()]

    if text("HDF"):
        return InsatHdfProduct(
            text("HDF"), latitude_path=text("LATITUDE_PATH", "Latitude"), longitude_path=text("LONGITUDE_PATH", "Longitude"),
            thermal_path=text("THERMAL_PATH") or None, secondary_thermal_path=text("SECONDARY_THERMAL_PATH") or None,
            fog_path=text("FOG_PATH") or None, cloud_mask_path=text("CLOUD_MASK_PATH") or None,
            quality_path=text("QUALITY_PATH") or None, fog_positive_values=codes("FOG_POSITIVE_VALUES"),
            fog_negative_values=codes("FOG_NEGATIVE_VALUES"), product_name=text("PRODUCT_NAME", "INSAT"))
    if text("FIXTURE"):
        return InsatJsonFixture.load(text("FIXTURE"))
    return None


def register_open_meteo() -> OpenMeteoPredictionProvider:
    """Register the ``open_meteo`` exposure model, configured from the environment."""
    from . import forecast_field
    from .api import register_exposure_model
    from .storage import load_env_file

    load_env_file()
    formula = os.environ.get("FOGROUTE_FOG_INDEX", "").strip() or DEFAULT_FORMULA
    if formula not in EXPOSURE_FORMULAS:
        raise ValueError(f"FOGROUTE_FOG_INDEX must be one of {sorted(EXPOSURE_FORMULAS)}")
    satellite = satellite_from_env()
    provider = OpenMeteoPredictionProvider(
        cell_deg=float(os.environ.get("FOGROUTE_FORECAST_CELL_DEG", "").strip() or 0.1),
        satellite_provider=satellite)
    exposure_of = EXPOSURE_FORMULAS[formula][0]
    forecast_field.configure(forecast_field.FieldSource(
        # Reads the store again nearly every time: a search may just have added to it.
        lambda step: OpenMeteoPredictionProvider(cell_deg=step, satellite_provider=satellite, ttl_s=1.0,
                                                 retry_s=1.0, stored_only=True),
        lambda prediction: None if (rate := exposure_of(prediction, 1.0)) is None else 100.0 * rate))
    register_exposure_model(
        MODEL_NAME, lambda spec, start: forecast_exposure(provider, formula), synthetic=False,
        travel_time=speed_hook_from_env())
    return provider


STATION_MODEL_NAME = "station_model"


def register_station_model(open_meteo_provider: OpenMeteoPredictionProvider):
    """Register the ``station_model`` exposure model: the station-level XGBoost
    predictor, spatially generalised (see ``pathfinding.station_model``), with
    ``open_meteo_provider`` as the fallback for every query it cannot answer
    (no nearby station, or beyond the model's 30-minute horizon).

    ``FOGROUTE_STATION_ROSTER_CSV`` points at the station roster (see
    ``data_pipeline.station_inventory``'s output). Missing or unreadable: the
    model answers nothing and every query falls through to Open-Meteo --
    registering ``station_model`` is then equivalent to ``open_meteo``, never
    a crash and never a silent "clear". That is today's actual state: no
    roster or METAR data has been fetched into this repository yet.

    Unlike ``visibility``, the station model never estimates a visibility
    figure (the trained model is a low-visibility classifier, not a
    regressor) -- only ``combined`` reads its ``risk_score``, so that is this
    model's formula regardless of ``FOGROUTE_FOG_INDEX``."""
    from .api import register_exposure_model
    from .station_model import FallbackPredictionProvider, StationModelPredictionProvider, load_station_roster
    from .storage import load_env_file

    load_env_file()
    default_roster_path = Path(__file__).resolve().parents[1] / "data" / "raw" / "north_india_stations.csv"
    roster_path = os.environ.get("FOGROUTE_STATION_ROSTER_CSV", "").strip() or (
        str(default_roster_path) if default_roster_path.is_file() else "")
    roster = []
    if roster_path:
        try:
            roster = load_station_roster(roster_path)
        except (FileNotFoundError, OSError, ValueError, KeyError) as error:
            log.warning("station roster unavailable (%s); station_model will defer to open_meteo for every query",
                       error)
    station_provider = StationModelPredictionProvider(roster)
    composite = FallbackPredictionProvider(station_provider, open_meteo_provider)
    composite.cell_deg = open_meteo_provider.cell_deg  # reuses Open-Meteo's lattice for sampling granularity

    formula = os.environ.get("FOGROUTE_STATION_FOG_INDEX", "").strip() or DEFAULT_FORMULA
    if formula not in EXPOSURE_FORMULAS:
        raise ValueError(f"FOGROUTE_STATION_FOG_INDEX must be one of {sorted(EXPOSURE_FORMULAS)}")
    exposure_of, units = EXPOSURE_FORMULAS[formula]

    def factory(spec, start):
        evaluator = PredictionExposureEvaluator(
            composite, exposure_of=exposure_of, units=units, linear=True, spacing_m=1_000.0,
            cell_deg=composite.cell_deg, slot_s=SLOT_S, block_cells=1, block_slots=1, max_cells=MAX_FORECAST_CELLS)
        evaluator.suggested_resolution_s = SLOT_S / 6
        evaluator.time_units = formula in TIME_UNIT_FORMULAS
        return evaluator

    # Station answers carry no visibility and so keep free-flow speeds; where
    # Open-Meteo answers, its visibility sets the speed (speed.py).
    register_exposure_model(STATION_MODEL_NAME, factory, synthetic=False, travel_time=speed_hook_from_env())
    return composite
