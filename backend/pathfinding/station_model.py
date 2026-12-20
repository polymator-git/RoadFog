"""Bridges the station-level XGBoost fog model (``models.fog_predictor``) into
the routing contracts, and composes it with another provider (in practice,
Open-Meteo) as a fallback.

Why a wrapper, not a replacement: the trained model forecasts 30 minutes ahead
*from a station's own recent observations* (``models.fog_predictor.FogPredictor``:
``LOOKBACK=12`` half-hour slots, ``prediction_horizon_minutes=30``). It cannot
speak to "fog in 3 hours at this road point" -- that is not a tuning limit, it
is what the model was trained to do. So it can only ever answer a query that is
both near a station and within its horizon; every other query must fall
through to a provider with real spatial and temporal coverage.

``StationModelPredictionProvider`` is honest about this: a query it cannot
answer comes back ``status="unavailable"``, same as any other missing-data
case (never "clear"). ``FallbackPredictionProvider`` is the thin piece that
asks a second provider for exactly the queries the first one could not
answer, preserving each source's own provenance -- nothing is blended or
silently guessed.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Sequence

from .forecast import FogPrediction, PredictionQuery
from .schemas import Coordinate

log = logging.getLogger(__name__)

EARTH_RADIUS_KM = 6371.0


def haversine_km(a: Coordinate, b: Coordinate) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    d = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(d))


@dataclass(frozen=True)
class Station:
    station_id: str
    position: Coordinate


def load_station_roster(path) -> list[Station]:
    """Reads a station roster CSV shaped like ``data_pipeline.station_inventory``'s
    output: columns ``stid``, ``lat``, ``lon`` (others ignored). Raises
    ``FileNotFoundError`` if ``path`` does not exist -- callers decide whether
    that means "run without a station model" or a real error."""
    import pandas as pd

    frame = pd.read_csv(path, usecols=["stid", "lat", "lon"])
    return [Station(str(row.stid).strip(), Coordinate(float(row.lat), float(row.lon)))
            for row in frame.itertuples()]


class StationModelPredictionProvider:
    """``FogPredictionProvider`` backed by the station-level XGBoost model,
    spatially generalised by inverse-distance weighting over nearby stations.

    ``predict_station_fn(station_id) -> dict`` defaults to
    ``models.fog_predictor.predict_station`` (the trained model); tests inject
    a fake one so they never need the real model file or METAR data to check
    the IDW/fallback/horizon mechanics.
    """

    source = "station-model"
    synthetic = False

    def __init__(self, roster: Sequence[Station], *, predict_station_fn: Callable[[str], dict] | None = None,
                 neighbours: int = 3, max_distance_km: float = 75.0, horizon_minutes: float = 30.0,
                 max_observation_age_minutes: float = 35.0, result_cache_ttl_s: float = 60.0):
        if neighbours < 1 or max_distance_km <= 0 or horizon_minutes <= 0:
            raise ValueError("neighbours, max_distance_km and horizon_minutes must be positive")
        if result_cache_ttl_s < 0:
            raise ValueError("result_cache_ttl_s must not be negative")
        self.roster = list(roster)
        if predict_station_fn is None:
            from models.fog_predictor import predict_station as predict_station_fn
        self._predict_station_fn = predict_station_fn
        self.neighbours, self.max_distance_km = neighbours, max_distance_km
        self.horizon_minutes, self.max_observation_age_minutes = horizon_minutes, max_observation_age_minutes
        self.result_cache_ttl_s = result_cache_ttl_s
        # One route-planning request can sample the same handful of nearby
        # stations hundreds of times (every edge, every time slot). The
        # model's own answer ("30 min from the latest observation") does not
        # depend on which of those slots is asking, so caching per station
        # for a short TTL turns O(queries) real predictions into O(stations)
        # -- without this, a single real corridor request could take minutes.
        self._result_cache: dict[str, tuple[float, dict | None]] = {}
        self._result_cache_lock = threading.Lock()
        self.stats = {"queries": 0, "answered": 0, "no_station_nearby": 0,
                      "outside_horizon": 0, "station_errors": 0, "cache_hits": 0, "cache_misses": 0}

    def _nearby(self, point: Coordinate) -> list[tuple[float, Station]]:
        ranked = sorted((haversine_km(point, s.position), s) for s in self.roster)
        return [(d, s) for d, s in ranked if d <= self.max_distance_km][:self.neighbours]

    def _station_result(self, station: Station):
        now = time.monotonic()
        with self._result_cache_lock:
            cached = self._result_cache.get(station.station_id)
            if cached is not None and now - cached[0] < self.result_cache_ttl_s:
                self.stats["cache_hits"] += 1
                return cached[1]
        self.stats["cache_misses"] += 1
        try:
            result = self._predict_station_fn(station.station_id)
        except Exception as error:  # a station's own data problem, not a crash
            log.debug("station model unavailable for %s: %s", station.station_id, error)
            self.stats["station_errors"] += 1
            result = None
        with self._result_cache_lock:
            self._result_cache[station.station_id] = (now, result)
        return result

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        return [self._predict_one(q) for q in queries]

    def _predict_one(self, query: PredictionQuery) -> FogPrediction:
        self.stats["queries"] += 1
        point = Coordinate(query.lat, query.lon)
        nearby = self._nearby(point)
        if not nearby:
            self.stats["no_station_nearby"] += 1
            return FogPrediction(query.time, self.source, status="unavailable")

        results = []
        for distance, station in nearby:
            result = self._station_result(station)
            if result is None:
                continue
            latest = datetime.fromisoformat(result["latest_observation"]).astimezone(timezone.utc) \
                if isinstance(result["latest_observation"], str) else result["latest_observation"]
            if latest.tzinfo is None:
                latest = latest.replace(tzinfo=timezone.utc)
            age_minutes = (query.time - latest).total_seconds() / 60.0
            if age_minutes < 0 or age_minutes > self.horizon_minutes:
                continue  # this station's forecast does not reach query.time
            results.append((distance, result))

        if not results:
            # Distinguish "no station near enough to ask" from "asked, but
            # every nearby station's data cannot speak to this time" -- both
            # are honestly unavailable, but the stats tell a different story.
            self.stats["outside_horizon"] += 1
            return FogPrediction(query.time, self.source, status="unavailable")

        weights = [1.0 / max(d, 0.1) ** 2 for d, _ in results]
        total_weight = sum(weights)
        probability = sum(w * r["low_visibility_probability"] for w, (_, r) in zip(weights, results)) / total_weight
        confidence = max(0.0, 1.0 - (results[0][0] / self.max_distance_km))
        self.stats["answered"] += 1
        return FogPrediction(
            query.time, self.source,
            risk_score=round(min(100.0, max(0.0, probability * 100.0)), 2),
            status="ok", confidence=round(confidence, 3), coverage="model_prediction")


class FallbackPredictionProvider:
    """Answers each query from ``primary``; any query ``primary`` could not
    answer (``status != "ok"``) is re-asked of ``fallback``, whose own answer
    (and provenance) is used as-is. Never blends the two for one query."""

    def __init__(self, primary, fallback):
        self.primary, self.fallback = primary, fallback
        self.stats = {"from_primary": 0, "from_fallback": 0}

    @property
    def source(self) -> str:
        return f"{self.primary.source}+{self.fallback.source}"

    @property
    def units(self) -> str:
        return getattr(self.fallback, "units", getattr(self.primary, "units", ""))

    @property
    def synthetic(self) -> bool:
        return bool(getattr(self.primary, "synthetic", False)) and bool(getattr(self.fallback, "synthetic", False))

    @property
    def interruptible(self) -> bool:
        return bool(getattr(self.fallback, "interruptible", False))

    def coverage(self):
        return getattr(self.fallback, "coverage", lambda: None)()

    def prefetch(self, points, start, end, **kwargs):
        load = getattr(self.fallback, "prefetch", None)
        if callable(load):
            load(points, start, end, **kwargs)

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        if not queries:
            return []
        primary_answers = self.primary.predict_batch(queries)
        needs_fallback = [i for i, a in enumerate(primary_answers) if a is None or a.status != "ok"]
        self.stats["from_primary"] += len(queries) - len(needs_fallback)
        if not needs_fallback:
            return list(primary_answers)
        fallback_answers = self.fallback.predict_batch([queries[i] for i in needs_fallback])
        self.stats["from_fallback"] += len(needs_fallback)
        answers = list(primary_answers)
        for i, answer in zip(needs_fallback, fallback_answers):
            answers[i] = answer
        return answers
