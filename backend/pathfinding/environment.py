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
from typing import Callable, NamedTuple, Sequence

import httpx

from services.graph_fog_scoring import score_weather_record, visibility_risk_index
from services.weather_api import fetch_forecast_for_coordinates

from .forecast import FogPrediction, PredictionQuery
from .prediction import PredictionExposureEvaluator
from .speed import VisibilitySpeedModel
from .travel_time import VisibilityTravelTime

log = logging.getLogger(__name__)

MODEL_NAME = "open_meteo"
HOUR = 3600
DAY = 86_400
SLOT_S = 1800.0        # half hours, so that every slot lies within one nearest hour
MAX_STALE_S = 6 * HOUR  # after failed downloads, how old a forecast may get before it counts as unknown
MAX_CACHED_CELL_DAYS = 20_000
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
    expires: float                 # monotonic; ask again after this
    downloaded: float              # monotonic, of the forecast in hand (-inf: none)
    retrieved_at: datetime | None  # the same on the wall clock
    stale: bool                    # past its time, but asking for a newer one failed


_NOTHING = _CellDay(-math.inf, -math.inf, None, False)


class OpenMeteoPredictionProvider:
    """Thread-safe hourly forecast grid, downloaded by cell and UTC day.

    ``cell_deg`` is the grid step; Open-Meteo's own grid over Northern India is
    about 0.07 degrees, so finer cells only repeat values and use up the API
    quota (each cell counts as one call). A query gets the forecast hour
    nearest to it, unchanged: nothing is interpolated, and ``valid_time`` is
    the hour it came from. Missing data gives status ``unavailable``.

    Forecasts are reused for ``ttl_s``. The weather models behind Open-Meteo
    run every 1 to 6 hours, and responses do not say which run they come
    from, so half an hour bounds how long a superseded one is used. A failed
    download is remembered for ``retry_s`` so that queued requests do not each
    wait for a dead service; meanwhile a forecast up to ``MAX_STALE_S`` old
    still serves, and ``freshness`` reports it as stale.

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
                 satellite_max_age_s: float = HOUR, ttl_s: float = 1800.0, retry_s: float = 60.0,
                 timeout_s: float = 15.0, now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        if cell_deg <= 0 or timeout_s <= 0 or not 1 <= horizon_days <= 16:
            raise ValueError("need a positive cell_deg and timeout_s, and horizon_days in 1..16")
        self.cell_deg, self.horizon_days = cell_deg, horizon_days
        self.satellite_provider, self.satellite_max_age_s = satellite_provider, satellite_max_age_s
        self.ttl_s, self.retry_s, self.timeout_s = ttl_s, retry_s, timeout_s
        self._now = now
        self._hours: dict[tuple[int, int, int], FogPrediction] = {}  # (i, j, hour since 1970)
        self._days: dict[tuple[int, int, int], _CellDay] = {}  # (i, j, day since 1970)
        self._lock = threading.Lock()        # guards the dicts, sets and stats; held briefly
        self._arrived = threading.Condition(self._lock)
        self._underway: set[tuple[int, int, int]] = set()  # cell days being downloaded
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
        now = time.monotonic()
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
            task = asyncio.ensure_future(fetch_forecast_for_coordinates(points, start, end))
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

        try:
            records, ok = asyncio.run(fetch()), True
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as error:
            # An outage means unknown fog, never a crash or clear roads.
            log.warning("Open-Meteo forecast unavailable: %s: %s", type(error).__name__, error)
            records, ok = [], False
        if records is None:
            return  # cancelled: says nothing about the service
        hours = {}
        for record in records:
            prediction = self._prediction(record)
            hours[(*self._cell(record["latitude"], record["longitude"]),
                   self._hour(prediction.valid_time))] = prediction
        with self._lock:
            self.stats["fetch_calls"] += 1
            self.stats["requested_points"] += len(points)
            self.stats["forecast_records"] += len(records)
            self.stats["failures"] += not ok
            if len(self._days) + len(cells) * len(days) > MAX_CACHED_CELL_DAYS:
                self._days.clear()
                self._hours.clear()
            now = time.monotonic()
            if ok:
                # The weather client may have answered from its own short cache.
                retrieved = min((_parse_utc(r["retrieved_at"]) for r in records if r.get("retrieved_at")),
                                default=self._now())
                self._days.update({(i, j, d): _CellDay(now + self.ttl_s, now, retrieved, False)
                                   for i, j in cells for d in range(days[0], days[-1] + 1)})
                self._hours.update(hours)
            else:  # keep using a recent forecast, marked stale; forget an old one
                for i, j, d in missing:
                    last = self._days.get((i, j, d), _NOTHING)
                    if now - last.downloaded > MAX_STALE_S:
                        last = _NOTHING
                        for hour in range(d * 24, (d + 1) * 24):
                            self._hours.pop((i, j, hour), None)
                    self._days[(i, j, d)] = last._replace(expires=now + self.retry_s,
                                                          stale=last.retrieved_at is not None)

    def freshness(self, points, start: datetime, end: datetime) -> dict:
        """How old the forecast for these places and times is: the oldest part counts."""
        cells = {self._cell(p.lat, p.lon) for p in points}
        days = range(self._hour(start) * HOUR // DAY, self._hour(end) * HOUR // DAY + 1)
        with self._lock:
            parts = [self._days.get((i, j, d), _NOTHING) for i, j in cells for d in days]
        retrieved = min((p.retrieved_at for p in parts if p.retrieved_at is not None), default=None)
        return {"provider": self.source, "weather_model": self.model, "retrieved_at": retrieved,
                "age_s": None if retrieved is None else max(0.0, (self._now() - retrieved).total_seconds()),
                "stale": any(p.stale for p in parts),
                "missing_share": sum(p.retrieved_at is None for p in parts) / len(parts) if parts else 0.0}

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
        with self._lock:
            known = sum(k in self._hours for k in keys)
            self.stats["cache_hits"] += known
            self.stats["cache_misses"] += len(keys) - known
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
        self._ensure(sorted({self._cell(p.lat, p.lon) for p in points}), self._hour(start), self._hour(end),
                     stop, timeout_s)


# --- exposure: the fog team's indices as additive costs ---

def visibility_fog_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    risk = visibility_risk_index(prediction.visibility_m) if prediction.status == "ok" else None
    return None if risk is None else risk / 100.0 * seconds


def combined_fog_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    if prediction.status != "ok" or prediction.risk_score is None:
        return None
    return prediction.risk_score / 100.0 * seconds


EXPOSURE_FORMULAS = {
    "visibility": (visibility_fog_seconds, "heuristic fog-seconds (visibility index)"),
    "combined": (combined_fog_seconds, "heuristic fog-seconds (combined weather index)"),
}


def forecast_exposure(provider: OpenMeteoPredictionProvider, formula: str = "visibility") -> PredictionExposureEvaluator:
    """A request's view of ``provider``, on the provider's own grid."""
    exposure_of, units = EXPOSURE_FORMULAS[formula]
    evaluator = PredictionExposureEvaluator(provider, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=1_000.0, cell_deg=provider.cell_deg, slot_s=SLOT_S,
                                            block_cells=1, block_slots=1, max_cells=MAX_FORECAST_CELLS)
    evaluator.suggested_resolution_s = SLOT_S / 6  # arrivals minutes apart meet the same hourly forecast
    return evaluator


# --- configuration and registration ---

def satellite_from_env(environ=os.environ):
    """The configured INSAT product, or the JSON test fixture, or ``None``."""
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
    formula = os.environ.get("FOGROUTE_FOG_INDEX", "").strip() or "visibility"
    if formula not in EXPOSURE_FORMULAS:
        raise ValueError(f"FOGROUTE_FOG_INDEX must be one of {sorted(EXPOSURE_FORMULAS)}")
    satellite = satellite_from_env()
    provider = OpenMeteoPredictionProvider(
        cell_deg=float(os.environ.get("FOGROUTE_FORECAST_CELL_DEG", "").strip() or 0.1),
        satellite_provider=satellite)
    exposure_of = EXPOSURE_FORMULAS[formula][0]
    forecast_field.configure(forecast_field.FieldSource(
        lambda step: OpenMeteoPredictionProvider(cell_deg=step, satellite_provider=satellite),
        lambda prediction: None if (rate := exposure_of(prediction, 1.0)) is None else 100.0 * rate))
    slow_down = os.environ.get("FOGROUTE_VISIBILITY_SPEEDS", "").strip().lower() not in ("0", "false", "no", "off")
    speeds = VisibilitySpeedModel()
    register_exposure_model(
        MODEL_NAME, lambda spec, start: forecast_exposure(provider, formula), synthetic=False,
        travel_time=(lambda base, exposure: VisibilityTravelTime(base, exposure, speeds)) if slow_down else None)
    return provider
