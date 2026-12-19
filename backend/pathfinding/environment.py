"""Adapters from FogRoute environmental records to the routing contracts.

The adapter keeps heuristic risk distinct from calibrated probability.  Routing
uses a non-negative risk exposure cost and falls back explicitly when weather
data is unavailable.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Sequence

from .forecast import FogPrediction, PredictionQuery
from .geo import point_at, edge_profile
from .schemas import Coordinate, RoadEdge
from .speed import VisibilitySpeedModel
from .travel_time import SampledVisibilityTravelTime
from models.fog_estimator import estimate_fog_favourability
from services.graph_fog_scoring import score_weather_record
from services.weather_api import fetch_forecast_for_coordinates

log = logging.getLogger(__name__)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("environment timestamps must be timezone-aware")
    return value.astimezone(timezone.utc)


def _risk(record: dict) -> tuple[float | None, str]:
    scored = score_weather_record(record)
    return scored.get("combined_road_risk_score"), scored.get("status", "unavailable")


def _satellite_record(provider, query: PredictionQuery, valid: datetime) -> dict | None:
    """Normalize fixture and HDF adapters without hiding their provenance."""
    if provider is None:
        return None
    try:
        value = provider.sample(query.lat, query.lon, valid)
    except TypeError:
        value = provider.sample(query.lat, query.lon)
    if value is None:
        return None
    if isinstance(value, dict):
        return value
    fields = (
        "latitude", "longitude", "valid_time", "source", "data_type",
        "brightness_temperature_k", "brightness_temperature_difference_k",
        "fog_indicator", "fog_flag", "cloud_mask", "quality_flag",
        "quality", "provenance",
    )
    return {name: getattr(value, name) for name in fields if getattr(value, name, None) is not None}


class OpenMeteoPredictionProvider:
    """Synchronous routing adapter over the existing batched async provider."""

    source = "Open-Meteo"
    synthetic = False

    def __init__(self, *, horizon_hours: int = 16, satellite_provider=None, cache_cell_deg: float = 0.05):
        if cache_cell_deg <= 0:
            raise ValueError("cache_cell_deg must be positive")
        self.horizon_hours = horizon_hours
        self.cache_cell_deg = cache_cell_deg
        self._cache: dict[tuple[float, float, datetime], FogPrediction] = {}
        self.satellite_provider = satellite_provider
        self.stats = {"fetch_calls": 0, "requested_points": 0, "forecast_records": 0,
                      "cache_hits": 0, "cache_misses": 0, "unavailable_points": 0}

    def _fetch(self, queries: Sequence[PredictionQuery]) -> None:
        if not queries:
            return
        def cell(value):
            return round(round(value / self.cache_cell_deg) * self.cache_cell_deg, 4)
        unique = {}
        for query in queries:
            unique.setdefault((cell(query.lat), cell(query.lon)), query)
        points = [{"lat": lat, "lon": lon} for lat, lon in unique]
        self.stats["fetch_calls"] += 1
        self.stats["requested_points"] += len(points)
        start = min(_utc(q.time) for q in queries) - timedelta(hours=1)
        end = max(_utc(q.time) for q in queries) + timedelta(hours=1)
        try:
            records = asyncio.run(fetch_forecast_for_coordinates(points, start, end))
        except Exception as error:
            # A weather outage must not crash graph search or turn unknown
            # visibility into clear conditions. The base road speed remains
            # available, while the exposure layer reports the missing source.
            log.warning("Open-Meteo forecast unavailable: %s", error)
            self.stats["unavailable_points"] += len(queries)
            for query in queries:
                key = (round(round(query.lat / self.cache_cell_deg) * self.cache_cell_deg, 4),
                       round(round(query.lon / self.cache_cell_deg) * self.cache_cell_deg, 4),
                       _utc(query.time).replace(minute=0, second=0, microsecond=0))
                self._cache[key] = FogPrediction(_utc(query.time), self.source, status="unavailable")
            return
        self.stats["forecast_records"] += len(records)
        grouped: dict[tuple[float, float], list[dict]] = {}
        for record in records:
            grouped.setdefault((cell(record["latitude"]), cell(record["longitude"])), []).append(record)
        for query in queries:
            key = (cell(query.lat), cell(query.lon), _utc(query.time).replace(minute=0, second=0, microsecond=0))
            candidates = grouped.get(key[:2], [])
            if not candidates:
                self.stats["unavailable_points"] += 1
                self._cache[key] = FogPrediction(_utc(query.time), self.source, status="unavailable")
                continue
            target = _utc(query.time)
            record = min(candidates, key=lambda item: abs(datetime.fromisoformat(item["valid_time"].replace("Z", "+00:00")) - target))
            valid = datetime.fromisoformat(record["valid_time"].replace("Z", "+00:00"))
            risk, status = _risk(record)
            satellite = _satellite_record(self.satellite_provider, query, valid)
            if satellite is not None:
                record["satellite_features"] = satellite
                record["satellite_fog_indicator"] = satellite.get("fog_indicator")
                record["satellite_source"] = satellite.get("source")
                risk, status = _risk(record)
            self._cache[key] = FogPrediction(valid, self.source, risk_score=risk, visibility_m=record.get("visibility_m"), satellite_features=satellite,
                                              status="ok" if risk is not None else status,
                                              confidence=0.8 if risk is not None else None, coverage="forecast")

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        missing = []
        for query in queries:
            key = (round(round(query.lat / self.cache_cell_deg) * self.cache_cell_deg, 4),
                   round(round(query.lon / self.cache_cell_deg) * self.cache_cell_deg, 4),
                   _utc(query.time).replace(minute=0, second=0, microsecond=0))
            if key not in self._cache:
                missing.append(query)
                self.stats["cache_misses"] += 1
            else:
                self.stats["cache_hits"] += 1
        if missing:
            self._fetch(missing)
        return [self._cache.get((round(round(q.lat / self.cache_cell_deg) * self.cache_cell_deg, 4),
                                round(round(q.lon / self.cache_cell_deg) * self.cache_cell_deg, 4),
                                _utc(q.time).replace(minute=0, second=0, microsecond=0)),
                                FogPrediction(_utc(q.time), self.source, status="unavailable")) for q in queries]

    def prefetch(self, points, start: datetime, end: datetime) -> None:
        """Fetch one batched weather-grid request for a graph corridor."""
        if end < start:
            raise ValueError("prefetch end precedes start")
        cells = {(round(round(point.lat / self.cache_cell_deg) * self.cache_cell_deg, 4),
                  round(round(point.lon / self.cache_cell_deg) * self.cache_cell_deg, 4)) for point in points}
        times = []
        current = _utc(start).replace(minute=0, second=0, microsecond=0)
        finish = _utc(end).replace(minute=0, second=0, microsecond=0)
        while current <= finish:
            times.append(current)
            current += timedelta(hours=1)
        self._fetch([PredictionQuery(lat, lon, when) for lat, lon in cells for when in times])


class VisibilityAwareTravelTime(SampledVisibilityTravelTime):
    """Free-flow travel time reduced monotonically by forecast visibility.

    Factors are intentionally configurable estimates, not universal legal speed
    limits.  Missing visibility preserves the base road speed and is reported
    by the environmental exposure layer.
    """

    source = "free_flow_visibility_adjusted_estimate"
    time_invariant = False

    def __init__(self, provider: OpenMeteoPredictionProvider, *, factors=None, **kwargs):
        super().__init__(provider, speed_model=VisibilitySpeedModel(factors), **kwargs)
        self.provider = provider
