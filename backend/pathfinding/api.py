"""HTTP API for the routing engine: ``POST /api/v1/optimize-route`` and friends.

Mounted by ``main.py`` next to the prototype endpoints, which are unchanged.

Exposure models are pluggable by name (``register_exposure_model``). Built in:

``synthetic``      fog patches given in the request (``SyntheticFogExposure``);
                   no patches means no fog. For demos and tests only.
``mock_provider``  the same patches served through ``MockFogProvider`` and the
                   batched ``PredictionExposureEvaluator``, exercising the path
                   a real forecast provider will take.

Every response says which model produced exposure and whether it is
synthetic: at the top level (``synthetic_exposure``), on each route's
exposure and in the warnings. Synthetic-ness is read from the evaluator
itself as well as from the registration, so a mock wrapped under another
name is still flagged. ``FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=0`` rejects
synthetic models outright (for production); ``FOGROUTE_DEFAULT_EXPOSURE_MODEL``
picks the model used when a request names none. Exposure is an uncalibrated
comparison aid, never a probability of fog or of an accident, and no route
is described as safe.

Concurrency: at most ``FOGROUTE_MAX_CONCURRENT_PLANS`` plans run at once per
process. The worker thread itself holds the slot, so a request that times
out (504) keeps its slot until its computation has really stopped; the
timeout also sets a cancel event that stops the searches cooperatively.

Nothing sent to clients carries server filesystem paths.
"""

import logging
import math
import os
import threading
import uuid
from dataclasses import replace
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from .corridor import CoverageError, GraphTooLargeError
from .costs import DetourBounds, ObjectiveWeights
from .forecast import ExposureEvaluator, FogZone, SyntheticFogExposure
from .optimizer import PlanCancelled, RouteRequest, RoutingEngine, RoutePlan
from .prediction import MockFogProvider, PredictionExposureEvaluator
from .environment import OpenMeteoPredictionProvider, VisibilityAwareTravelTime
from .travel_time import FifoEnvelopeTravelTime
from .algorithms import ALGORITHM_REGISTRY
from data_pipeline.satellite.insat import InsatHdfProduct, InsatJsonFixture
from .schemas import Closure, Coordinate, VehicleProfile
from .geo import edge_profile, point_at, haversine_m
from .forecast import PredictionQuery
from .storage import StorageUnavailableError
from .traversal import route_geometry

API_VERSION = "1"
ENGINE_VERSION = "fogroute-pathfinding/0.7"
DISCLAIMER = ("Advisory comparison of predicted fog exposure. Exposure is an uncalibrated score, not a "
              "probability of fog or of an accident; no route is guaranteed safe. ETAs are free-flow "
              "estimates without live traffic or closures.")
GRACE_S = 10.0
PREWARM_TIMEOUT_S = 120.0
MAX_CONCURRENT = int(os.environ.get("FOGROUTE_MAX_CONCURRENT_PLANS", "2"))
SYNTHETIC_WARNING = "exposure is SYNTHETIC test data, not a forecast"

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["routing"])


# --- request models ---

class Point(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)

    def coordinate(self) -> Coordinate:
        return Coordinate(self.lat, self.lon)


class FogPatch(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_m: float = Field(gt=0, le=200_000)
    intensity: float = Field(default=1.0, ge=0, le=1)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None


class ExposureSpec(BaseModel):
    model: str | None = Field(default=None, description="default: FOGROUTE_DEFAULT_EXPOSURE_MODEL or synthetic")
    patches: list[FogPatch] = Field(default_factory=list, max_length=100)
    coverage_hours: float | None = Field(default=None, gt=0, le=240,
                                         description="forecast valid from the earliest departure for this long")


class PreferencesIn(BaseModel):
    time_weight: float = Field(default=1.0, ge=0, le=100)
    distance_weight: float = Field(default=0.0, ge=0, le=100)
    exposure_weight: float = Field(default=1.0, ge=0, le=100)
    max_extra_ratio: float | None = Field(default=0.25, ge=0, le=3)
    max_extra_minutes: float | None = Field(default=None, ge=0, le=600)
    wait_weight: float = Field(default=1.0, ge=0, le=10)
    exposure_ref: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _check(self):
        if self.time_weight + self.distance_weight + self.exposure_weight == 0:
            raise ValueError("at least one weight must be positive")
        if self.max_extra_ratio is None and self.max_extra_minutes is None:
            raise ValueError("a detour limit is required (max_extra_ratio or max_extra_minutes)")
        return self


class VehicleIn(BaseModel):
    mode: Literal["motorcar", "motorcycle", "hgv", "bus"] = "motorcar"
    height_m: float | None = Field(default=None, gt=0, le=10)
    width_m: float | None = Field(default=None, gt=0, le=10)
    length_m: float | None = Field(default=None, gt=0, le=50)
    weight_t: float | None = Field(default=None, gt=0, le=100)


class ClosureIn(BaseModel):
    way_ids: list[int] = Field(default_factory=list, max_length=1000)
    node_ids: list[int] = Field(default_factory=list, max_length=1000)
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    reason: str = Field(default="closure", max_length=200)


class OptionsIn(BaseModel):
    alternatives: int = Field(default=2, ge=0, le=5, description="extra diverse routes beyond the fixed roles")
    pareto: bool = False
    time_budget_s: float = Field(default=30.0, ge=1, le=120)
    time_resolution_s: float = Field(default=60.0, ge=0, le=900)
    departure_step_minutes: float = Field(default=30.0, ge=5, le=180)
    departure_refine_minutes: float = Field(default=5.0, ge=1, le=60)
    max_departure_searches: int = Field(default=6, ge=0, le=20)
    include_geometry: bool = True
    include_segments: bool = False


class OptimizeRouteRequest(BaseModel):
    origin: Point
    destination: Point
    departure_time: AwareDatetime | None = Field(default=None, description="earliest departure; default now")
    latest_departure: AwareDatetime | None = None
    arrival_deadline: AwareDatetime | None = None
    timezone: str | None = Field(default=None, description="IANA zone for displayed times; default region's")
    preferences: PreferencesIn = Field(default_factory=PreferencesIn)
    vehicle: VehicleIn = Field(default_factory=VehicleIn)
    closures: list[ClosureIn] = Field(default_factory=list, max_length=50)
    exposure: ExposureSpec = Field(default_factory=ExposureSpec)
    options: OptionsIn = Field(default_factory=OptionsIn)
    algorithm: Literal["astar", "time_dependent", "time_dependent_astar"] = Field(
        default="time_dependent_astar",
        description="The only implementation is time-dependent A*; the other values are compatibility aliases.",
    )

    @field_validator("timezone")
    @classmethod
    def _zone(cls, value):
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as error:
                raise ValueError(f"unknown timezone {value!r}") from error
        return value

    @model_validator(mode="after")
    def _times(self):
        if self.latest_departure is not None:
            if self.departure_time is None:
                raise ValueError("latest_departure needs departure_time")
            if self.latest_departure < self.departure_time:
                raise ValueError("latest_departure is before departure_time")
            if self.latest_departure - self.departure_time > timedelta(hours=24):
                raise ValueError("departure window longer than 24 h")
        if self.arrival_deadline is not None and self.departure_time is not None \
                and self.arrival_deadline <= self.departure_time:
            raise ValueError("arrival_deadline must be after departure_time")
        return self


# --- exposure models ---

ExposureFactory = Callable[[ExposureSpec, datetime], ExposureEvaluator]


def _patches(spec: ExposureSpec):
    return [(Coordinate(p.lat, p.lon), p.radius_m, p.intensity, p.start, p.end) for p in spec.patches]


def _coverage(spec: ExposureSpec, start: datetime):
    if spec.coverage_hours is None:
        return None
    return (start - timedelta(minutes=1), start + timedelta(hours=spec.coverage_hours))


def _synthetic(spec: ExposureSpec, start: datetime) -> ExposureEvaluator:
    zones = [FogZone(c, r, i, s, e) for c, r, i, s, e in _patches(spec)]
    return SyntheticFogExposure(zones, horizon=_coverage(spec, start), spacing_m=200.0)


def _mock_provider(spec: ExposureSpec, start: datetime) -> ExposureEvaluator:
    coverage = _coverage(spec, start) or (start - timedelta(minutes=1), start + timedelta(hours=48))
    provider = MockFogProvider(_patches(spec), coverage[0], coverage[1] - coverage[0])
    return PredictionExposureEvaluator(provider)


_satellite_fixture = None
_satellite_hdf = None
_fixture_path = os.environ.get("FOGROUTE_INSAT_FIXTURE", "").strip()
if _fixture_path and Path(_fixture_path).is_file():
    _satellite_fixture = InsatJsonFixture.load(_fixture_path)
_hdf_path = os.environ.get("FOGROUTE_INSAT_HDF", "").strip()
if _hdf_path and Path(_hdf_path).is_file():
    def _csv_ints(name):
        return [int(value.strip()) for value in os.environ.get(name, "").split(",") if value.strip()]
    _satellite_hdf = InsatHdfProduct(
        _hdf_path,
        latitude_path=os.environ.get("FOGROUTE_INSAT_LATITUDE_PATH", "Latitude"),
        longitude_path=os.environ.get("FOGROUTE_INSAT_LONGITUDE_PATH", "Longitude"),
        thermal_path=os.environ.get("FOGROUTE_INSAT_THERMAL_PATH", "") or None,
        secondary_thermal_path=os.environ.get("FOGROUTE_INSAT_SECONDARY_THERMAL_PATH", "") or None,
        fog_path=os.environ.get("FOGROUTE_INSAT_FOG_PATH", "") or None,
        cloud_mask_path=os.environ.get("FOGROUTE_INSAT_CLOUD_MASK_PATH", "") or None,
        quality_path=os.environ.get("FOGROUTE_INSAT_QUALITY_PATH", "") or None,
        fog_positive_values=_csv_ints("FOGROUTE_INSAT_FOG_POSITIVE_VALUES"),
        fog_negative_values=_csv_ints("FOGROUTE_INSAT_FOG_NEGATIVE_VALUES"),
        product_name=os.environ.get("FOGROUTE_INSAT_PRODUCT_NAME", "INSAT"),
    )
_open_meteo_provider = OpenMeteoPredictionProvider(satellite_provider=_satellite_hdf or _satellite_fixture)


def _open_meteo(spec: ExposureSpec, start: datetime) -> ExposureEvaluator:
    """Real forecast-backed exposure using the existing Open-Meteo adapter."""
    return PredictionExposureEvaluator(_open_meteo_provider)


def _synthetic_travel_time(spec: ExposureSpec, start: datetime):
    """Use the deterministic provider for offline/demo route validation.

    This keeps synthetic requests independent of the live weather network;
    production requests still use the Open-Meteo-backed provider below.
    """
    provider = MockFogProvider(_patches(spec), start - timedelta(minutes=1), timedelta(hours=48))
    if not spec.patches:
        # No synthetic weather signal means the travel-time field is static;
        # use the exact static provider so large road-store fixtures remain a
        # useful connectivity test.
        from .travel_time import FreeFlowTravelTime
        return FreeFlowTravelTime()
    # The synthetic provider is static in time unless a patch window is
    # supplied, so keeping this path unwrapped makes large fixture routes
    # practical. Production forecast-backed requests use the FIFO wrapper.
    return VisibilityAwareTravelTime(provider)


EXPOSURE_MODELS: dict[str, tuple[ExposureFactory, bool]] = {
    "synthetic": (_synthetic, True),
    "mock_provider": (_mock_provider, True),
    "open_meteo": (_open_meteo, False),
}


def register_exposure_model(name: str, factory: ExposureFactory, *, synthetic: bool = False) -> None:
    """Make an exposure model selectable by ``exposure.model`` (e.g. the fog team's).

    ``synthetic=False`` is a claim that the model is a real forecast; an
    evaluator or provider marked ``synthetic`` is flagged regardless."""
    EXPOSURE_MODELS[name] = (factory, synthetic)


def _env_flag(name: str, default: bool) -> bool:
    from .storage import load_env_file
    load_env_file()
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value not in ("0", "false", "no", "off")


def default_exposure_model() -> str:
    from .storage import load_env_file
    load_env_file()
    return os.environ.get("FOGROUTE_DEFAULT_EXPOSURE_MODEL", "").strip() or "synthetic"


def synthetic_allowed() -> bool:
    return _env_flag("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE", True)


def is_synthetic(evaluator) -> bool:
    """True if the evaluator, or the provider behind it, declares itself synthetic."""
    return bool(getattr(evaluator, "synthetic", False)
                or getattr(getattr(evaluator, "provider", None), "synthetic", False))


# --- engine ---

_engine: RoutingEngine | None = None
_engine_lock = threading.Lock()


class PlanSlots:
    """At most ``capacity`` plans at once, held by the worker threads themselves.

    A request that times out abandons its thread, but the thread keeps its
    slot until it returns, so abandoned work never lets more than
    ``capacity`` computations run. Waiters give up when cancelled.
    """

    def __init__(self, capacity: int):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self.capacity = capacity
        self._cond = threading.Condition()
        self.running = self.waiting = 0

    def acquire(self, cancel: threading.Event) -> bool:
        with self._cond:
            self.waiting += 1
            try:
                while self.running >= self.capacity:
                    if cancel.is_set():
                        return False
                    self._cond.wait(0.05)
                if cancel.is_set():
                    return False
                self.running += 1
                return True
            finally:
                self.waiting -= 1

    def release(self) -> None:
        with self._cond:
            self.running -= 1
            self._cond.notify()

    def snapshot(self) -> dict:
        with self._cond:
            return {"running": self.running, "waiting": self.waiting, "capacity": self.capacity}


_slots = PlanSlots(MAX_CONCURRENT)


def _in_slot(work: Callable[[threading.Event], object], cancel: threading.Event):
    if not _slots.acquire(cancel):
        raise PlanCancelled("cancelled while waiting for a slot")
    try:
        return work(cancel)
    finally:
        _slots.release()


async def _run_limited(work: Callable[[threading.Event], object], timeout_s: float):
    """Run ``work(cancel)`` in a worker thread holding a plan slot; 504 on timeout.

    On timeout or client disconnect the cancel event is set: a queued call
    never starts, a running plan stops at its next cancellation check."""
    cancel = threading.Event()
    try:
        with anyio.fail_after(timeout_s):
            return await anyio.to_thread.run_sync(_in_slot, work, cancel, abandon_on_cancel=True)
    except TimeoutError as error:
        raise HTTPException(504, {"code": "timeout", "message": "routing exceeded its time budget"}) from error
    finally:
        cancel.set()


# --- client-safe errors ---

def public_message(message: str) -> str:
    """``message`` with server filesystem paths replaced by placeholders."""
    from .storage import cache_dir, data_layout
    try:
        roots = {str(data_layout().root): "<data>", str(cache_dir()): "<cache>", str(Path.home()): "~"}
    except Exception:  # never let redaction itself fail a response
        roots = {}
    for root, label in sorted(roots.items(), key=lambda kv: -len(kv[0])):
        if root and root != "/":
            message = message.replace(root, label)
    return message


def _storage_error(error: Exception) -> HTTPException:
    log.warning("road data storage unavailable: %s", error)
    return HTTPException(503, {"code": "storage_unavailable",
                               "message": "road data storage is unavailable; see the server log"})


def default_engine() -> RoutingEngine:
    global _engine
    with _engine_lock:
        if _engine is None:
            from .regions import RegionRegistry, load_regions
            from .corridor import DEFAULT_EXPANSION
            configs = load_regions()
            registry = RegionRegistry(configs)
            configured_rank = os.environ.get("FOGROUTE_ROUTE_MAX_RANK")
            specs = DEFAULT_EXPANSION
            if configured_rank is not None:
                rank = int(configured_rank)
                if rank < 0:
                    raise ValueError("FOGROUTE_ROUTE_MAX_RANK must be nonnegative")
                specs = tuple(replace(spec, max_rank=min(spec.max_rank, rank)) for spec in DEFAULT_EXPANSION)

            def travel_time(provider):
                config = configs.get(getattr(provider, "region", None))
                sampled = VisibilityAwareTravelTime(_open_meteo_provider,
                                                    speeds_kph=config.default_speeds_kph if config else None,
                                                    max_sample_spacing_m=float(os.environ.get(
                                                        "FOGROUTE_VISIBILITY_SAMPLE_SPACING_M", "2000")))
                return FifoEnvelopeTravelTime(
                    sampled,
                    # Coarse by default: a regional graph cannot afford a
                    # 15-minute envelope evaluation on every explored edge.
                    # The represented piecewise-linear envelope remains FIFO;
                    # callers can tighten this for small corridors.
                    grid_s=float(os.environ.get("FOGROUTE_FIFO_GRID_S", "86400")),
                    horizon_s=float(os.environ.get("FOGROUTE_FIFO_HORIZON_S", str(24 * 3600))),
                )

            _engine = RoutingEngine(registry.select, specs=specs, travel_time=travel_time,
                                    cache_size=int(os.environ.get("FOGROUTE_GRAPH_CACHE", "3")))
            _engine.region_timezones = {rid: c.timezone for rid, c in configs.items()}
            _engine.registry = registry
        return _engine


def get_engine() -> RoutingEngine:
    return default_engine()


# --- response building ---

def _iso(t: datetime | None, zone) -> str | None:
    return None if t is None else t.astimezone(zone).isoformat()


def _round(x, digits=1):
    return None if x is None or (isinstance(x, float) and not math.isfinite(x)) else round(x, digits)


def _visibility_severity(visibility_m, risk_score=None):
    """Operational warning bands; thresholds are configurable policy, not probabilities."""
    if visibility_m is None and risk_score is None:
        return "UNKNOWN"
    if visibility_m is not None:
        if visibility_m < 500:
            return "SEVERE"
        if visibility_m < 1_000:
            return "HIGH"
        if visibility_m < 2_000:
            return "MODERATE"
        return "CLEAR"
    if risk_score is not None:
        return "HIGH" if risk_score >= 80 else "MODERATE" if risk_score >= 60 else "CLEAR"
    return "UNKNOWN"


def _route_json(index, scored, plan: RoutePlan, zone, include_geometry, include_segments, base, synthetic, exposure):
    cand = scored.candidate
    ev, m = cand.evaluation, cand.metrics
    out = {
        "id": f"r{index}",
        "roles": list(scored.roles),
        "explanation": cand.explanation or "leave at the earliest time, for comparison",
        "departure": _iso(scored.departure, zone),
        "arrival": _iso(ev.arrival, zone),
        "wait_s": _round(scored.wait_s),
        "drive_s": _round(m.drive_s),
        "total_s": _round(m.total_s),
        "length_m": _round(m.length_m),
        "exposure": {"value": _round(m.exposure, 2), "status": m.exposure_status, "units": ev.exposure_units,
                     "synthetic": synthetic},
        "objective": {"value": _round(scored.objective.value, 4), "time": _round(scored.objective.time, 4),
                      "distance": _round(scored.objective.distance, 4),
                      "exposure": _round(scored.objective.exposure, 4), "rankable": scored.objective.rankable},
        "approximate": cand.approximate,
        "valid": ev.valid,
        "edges": len(cand.path.edges),
    }
    if base is not None:
        bm = base.candidate.metrics
        change = None if m.exposure is None or bm.exposure is None else m.exposure - bm.exposure
        out["vs_fastest"] = {
            "extra_drive_s": _round(m.drive_s - bm.drive_s), "extra_m": _round(m.length_m - bm.length_m),
            "arrival_change_s": _round((ev.arrival - base.candidate.evaluation.arrival).total_seconds()),
            "exposure_change": _round(change, 2),
            "exposure_change_ratio": _round(change / bm.exposure, 3) if change is not None and bm.exposure else None,
        }
    offsets: list[int] = []
    if include_geometry or include_segments:
        line = route_geometry(plan.graph, cand.path, offsets)
        if include_geometry:
            out["geometry"] = [[round(p.lat, 6), round(p.lon, 6)] for p in line]
    if include_segments:
        segments = []
        for t, start_index in zip(ev.traversals, offsets):
            edge = plan.graph.edges[t.edge_id]
            visibility_m = None
            forecast = None
            prediction = getattr(exposure, "prediction", None)
            if callable(prediction):
                midpoint = point_at(edge.geometry, edge_profile(edge.geometry), (t.start_fraction + t.end_fraction) / 2)
                forecast = prediction(midpoint, t.entry_time + (t.exit_time - t.entry_time) / 2)
                visibility_m = getattr(forecast, "visibility_m", None) if forecast else None
            segments.append({
                "edge": list(t.edge_id), "way_ids": list(edge.way_ids), "road_class": edge.road_class,
                "name": edge.tags.get("name"), "entry": _iso(t.entry_time, zone), "exit": _iso(t.exit_time, zone),
                "length_m": _round(t.length_m), "duration_s": _round(t.duration_s, 2),
                "effective_speed_kmh": _round(t.length_m / t.duration_s * 3.6, 2) if t.duration_s else None,
                "predicted_visibility_m": _round(visibility_m),
                "fog_score": _round(getattr(forecast, "risk_score", None) if forecast else None),
                "severity": _visibility_severity(visibility_m, getattr(forecast, "risk_score", None) if forecast else None),
                "confidence": _round(getattr(forecast, "confidence", None) if forecast else None, 3),
                "data_source": getattr(forecast, "source", None) if forecast else None,
                "data_valid_time": _iso(getattr(forecast, "valid_time", None), zone) if forecast else None,
                "exposure": _round(t.exposure.cost, 3), "exposure_status": t.exposure.status,
                "geometry_start": start_index,
            })
        out["segments"] = segments
        visible = [s["predicted_visibility_m"] for s in segments if s["predicted_visibility_m"] is not None]
        out["fog_summary"] = {
            "minimum_visibility_m": min(visible) if visible else None,
            "high_or_severe_segments": sum(s["severity"] in ("HIGH", "SEVERE") for s in segments),
            "unknown_segments": sum(s["severity"] == "UNKNOWN" for s in segments),
            "overall_severity": max((s["severity"] for s in segments), key=("UNKNOWN", "CLEAR", "MODERATE", "HIGH", "SEVERE").index, default="UNKNOWN"),
        }
    return out


def _departure_json(plan: RoutePlan, zone):
    d = plan.departure_result
    if d is None:
        return None

    def option(o):
        m = o.evaluation.metrics if o.evaluation else None
        return {"departure": _iso(o.departure, zone), "wait_s": _round(o.wait_s), "status": o.status,
                "arrival": _iso(o.arrival, zone), "drive_s": _round(m.drive_s) if m else None,
                "exposure": _round(m.exposure, 2) if m else None, "length_m": _round(m.length_m) if m else None,
                "objective": _round(o.value, 4) if math.isfinite(o.value) else None,
                "lower_bound": _round(o.lower_bound, 4), "approximate": o.approximate}

    return {
        "optimised": True,
        "best": option(d.best) if d.best else None,
        "leave_now": option(d.leave_now) if d.leave_now else None,
        "options": [option(o) for o in d.options],
        "frontier": [option(o) for o in d.frontier],
        "stats": d.stats.__dict__,
    }


def plan_response(plan: RoutePlan, request: OptimizeRouteRequest, exposure: ExposureEvaluator, synthetic: bool,
                  zone, start: datetime, model: str) -> dict:
    opts = request.options
    routes = []
    base = next((r for r in plan.routes if "fastest" in r.roles), None)
    for i, scored in enumerate(plan.routes):
        routes.append(_route_json(i, scored, plan, zone, opts.include_geometry, opts.include_segments,
                                  base if scored is not base else None, synthetic, exposure))
    chosen = [r for r, s in zip(routes, plan.routes) if "leave_now" not in s.roles]
    rankable = [r for r in chosen if r["objective"]["rankable"]]
    recommended = min(rankable, key=lambda r: r["objective"]["value"])["id"] if rankable else None
    graph_meta = plan.graph.metadata if plan.graph is not None else {}
    alternatives = plan.alternatives
    return {
        "api_version": API_VERSION,
        "status": plan.status,
        "synthetic_exposure": synthetic,
        "region": plan.region,
        "timezone": str(zone),
        "requested_departure": _iso(start, zone),
        "departure": _iso(plan.departure, zone),
        "recommended": recommended,
        "routes": routes,
        "departure_optimisation": _departure_json(plan, zone),
        "rejected": [{"role": r.role, "reason": r.reason} for r in alternatives.rejected] if alternatives else [],
        "scales": plan.scales.__dict__ if plan.scales else None,
        "horizon_s": _round(alternatives.horizon_s) if alternatives else None,
        "provenance": {
            "engine": ENGINE_VERSION,
            "algorithm": ALGORITHM_REGISTRY.resolve(request.algorithm).name,
            "graph": {k: graph_meta.get(k) for k in ("source", "region", "osm_timestamp", "built_at")},
            "corridor": plan.graph_info.get("corridor"),
            "travel_time": "visibility_sampled_fifo_envelope_estimate",
            "exposure": {"model": model, "source": exposure.source, "units": exposure.units,
                         "synthetic": synthetic},
        },
        "graph": {k: v for k, v in plan.graph_info.items() if k != "corridor"},
        "timings": plan.timings,
        "warnings": list(plan.warnings) + ([SYNTHETIC_WARNING] if synthetic else []),
        "disclaimer": DISCLAIMER,
    }


def to_engine_request(body: OptimizeRouteRequest, start: datetime) -> RouteRequest:
    p = body.preferences
    closures = tuple(Closure(way_ids=frozenset(c.way_ids), node_ids=frozenset(c.node_ids), start=c.start,
                             end=c.end, reason=c.reason) for c in body.closures)
    o = body.options
    return RouteRequest(
        origin=body.origin.coordinate(), destination=body.destination.coordinate(), departure=start,
        latest_departure=body.latest_departure, arrival_deadline=body.arrival_deadline,
        weights=ObjectiveWeights(p.time_weight, p.distance_weight, p.exposure_weight),
        detour=DetourBounds(p.max_extra_minutes * 60 if p.max_extra_minutes is not None else None,
                            p.max_extra_ratio),
        wait_weight=p.wait_weight, exposure_ref=p.exposure_ref,
        profile=VehicleProfile(**body.vehicle.model_dump()), closures=closures,
        extra_alternatives=o.alternatives, pareto=o.pareto, time_resolution_s=o.time_resolution_s,
        departure_step_s=o.departure_step_minutes * 60, departure_refine_s=o.departure_refine_minutes * 60,
        max_departure_searches=o.max_departure_searches, time_budget_s=o.time_budget_s)


def _synthetic_refused(model: str) -> HTTPException:
    return HTTPException(422, {"code": "synthetic_exposure_disabled",
                               "message": f"exposure model {model!r} is synthetic, and synthetic exposure is"
                                          " disabled on this server"})


def optimize(body: OptimizeRouteRequest, engine: RoutingEngine, cancel: threading.Event | None = None) -> dict:
    """Synchronous core of the endpoint (also usable without HTTP)."""
    model = body.exposure.model or default_exposure_model()
    if model not in EXPOSURE_MODELS:
        raise HTTPException(422, {"code": "unknown_exposure_model",
                                  "message": f"unknown exposure model {model!r}; available: {sorted(EXPOSURE_MODELS)}"})
    factory, registered_synthetic = EXPOSURE_MODELS[model]
    if registered_synthetic and not synthetic_allowed():
        raise _synthetic_refused(model)
    start = (body.departure_time or datetime.now(timezone.utc)).astimezone(timezone.utc)
    exposure = factory(body.exposure, start)
    synthetic = registered_synthetic or is_synthetic(exposure)
    if synthetic and not registered_synthetic:
        log.warning("exposure model %r is registered as real but returned a synthetic evaluator", model)
        if not synthetic_allowed():
            raise _synthetic_refused(model)
    try:
        request = to_engine_request(body, start)
        override = _synthetic_travel_time(body.exposure, start) if synthetic else None
        plan = engine.plan(request, exposure, cancel=cancel, algorithm=ALGORITHM_REGISTRY.resolve(body.algorithm),
                           travel_time_override=override)
    except CoverageError as error:
        raise HTTPException(422, {"code": "outside_coverage", "message": public_message(str(error))}) from error
    except GraphTooLargeError as error:
        raise HTTPException(422, {"code": "graph_too_large", "message": public_message(str(error))}) from error
    except StorageUnavailableError as error:
        raise _storage_error(error) from error
    except ValueError as error:
        raise HTTPException(422, {"code": "invalid_request", "message": public_message(str(error))}) from error
    zone_name = body.timezone or getattr(engine, "region_timezones", {}).get(plan.region) or "UTC"
    return plan_response(plan, body, exposure, synthetic, ZoneInfo(zone_name), start, model)


@router.post("/optimize-route")
async def optimize_route(body: OptimizeRouteRequest, engine: RoutingEngine = Depends(get_engine)):
    """Fog-aware route alternatives and, given a window, the best departure time."""
    return await _run_limited(lambda cancel: optimize(body, engine, cancel),
                              body.options.time_budget_s + GRACE_S)


class PrewarmIn(BaseModel):
    origin: Point
    destination: Point


class NavigationStartIn(BaseModel):
    route: OptimizeRouteRequest
    simulated: bool = True


class NavigationLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    timestamp: AwareDatetime
    force_reroute: bool = False


_navigation_sessions: dict[str, dict] = {}
_navigation_lock = threading.Lock()
NAVIGATION_REFRESH_S = 300.0
NAVIGATION_MOVE_M = 250.0


@router.post("/navigation/start")
async def navigation_start(body: NavigationStartIn, engine: RoutingEngine = Depends(get_engine)):
    """Start a poll-based navigation session.

    GPS is supplied by the client; ``simulated=true`` is an explicit
    development mode. Weather refreshes trigger bounded replanning from the
    latest reported position, never from completed route geometry.
    """
    result = await _run_limited(lambda cancel: optimize(body.route, engine, cancel),
                                body.route.options.time_budget_s + GRACE_S)
    session_id = uuid.uuid4().hex
    now = datetime.now(timezone.utc)
    with _navigation_lock:
        _navigation_sessions[session_id] = {
            "route": body.route, "simulated": body.simulated, "current": body.route.origin,
            "last_update": now, "last_plan": result, "updates": 0,
        }
    return {"session_id": session_id, "simulated": body.simulated, "rerouted": False,
            "poll_interval_s": NAVIGATION_REFRESH_S, "route": result,
            "warning": "SIMULATED LOCATION" if body.simulated else None}


@router.post("/navigation/{session_id}/location")
async def navigation_location(session_id: str, body: NavigationLocationIn,
                              engine: RoutingEngine = Depends(get_engine)):
    with _navigation_lock:
        session = _navigation_sessions.get(session_id)
    if session is None:
        raise HTTPException(404, {"code": "navigation_not_found", "message": "navigation session not found"})
    point = Point(lat=body.lat, lon=body.lon)
    timestamp = body.timestamp.astimezone(timezone.utc)
    old = session["current"].coordinate()
    moved = haversine_m(old, point.coordinate())
    elapsed = (timestamp - session["last_update"]).total_seconds()
    if not body.force_reroute and elapsed < NAVIGATION_REFRESH_S and moved < NAVIGATION_MOVE_M:
        session["current"] = point
        return {"session_id": session_id, "simulated": session["simulated"], "rerouted": False,
                "reason": "refresh_interval_not_reached", "remaining_route": session["last_plan"]}
    route_request = session["route"].model_copy(deep=True, update={
        "origin": point, "departure_time": timestamp, "latest_departure": None, "arrival_deadline": None,
        "options": session["route"].options.model_copy(update={"alternatives": 1}),
    })
    result = await _run_limited(lambda cancel: optimize(route_request, engine, cancel),
                                route_request.options.time_budget_s + GRACE_S)
    with _navigation_lock:
        session["route"] = route_request
        session["current"] = point
        session["last_update"] = timestamp
        session["last_plan"] = result
        session["updates"] += 1
    return {"session_id": session_id, "simulated": session["simulated"], "rerouted": True,
            "reason": "scheduled_refresh_or_material_position_change", "remaining_route": result}


@router.get("/navigation/{session_id}")
def navigation_status(session_id: str):
    with _navigation_lock:
        session = _navigation_sessions.get(session_id)
    if session is None:
        raise HTTPException(404, {"code": "navigation_not_found", "message": "navigation session not found"})
    return {"session_id": session_id, "simulated": session["simulated"], "current": session["current"].model_dump(),
            "updates": session["updates"], "route": session["last_plan"],
            "poll_interval_s": NAVIGATION_REFRESH_S}


@router.delete("/navigation/{session_id}")
def navigation_stop(session_id: str):
    with _navigation_lock:
        removed = _navigation_sessions.pop(session_id, None)
    if removed is None:
        raise HTTPException(404, {"code": "navigation_not_found", "message": "navigation session not found"})
    return {"session_id": session_id, "stopped": True}


@router.post("/routing/prewarm")
async def prewarm(body: PrewarmIn, engine: RoutingEngine = Depends(get_engine)):
    """Load (and cache) the corridor graph for a journey ahead of requests."""
    def run():
        from .feasibility import FeasibilityPolicy
        provider = engine.select_provider(body.origin.coordinate(), body.destination.coordinate())
        _, info, connected = engine._graph(provider, body.origin.coordinate(), body.destination.coordinate(),
                                           FeasibilityPolicy(), None, 250.0)
        return {**{k: v for k, v in info.items() if k not in ("corridor", "probe")}, "connected": connected}
    try:
        return await _run_limited(lambda cancel: run(), PREWARM_TIMEOUT_S)
    except CoverageError as error:
        raise HTTPException(422, {"code": "outside_coverage", "message": public_message(str(error))}) from error
    except GraphTooLargeError as error:
        raise HTTPException(422, {"code": "graph_too_large", "message": public_message(str(error))}) from error
    except StorageUnavailableError as error:
        raise _storage_error(error) from error


def _public_storage() -> dict:
    """Storage health without paths or file listings (those: ``python -m pathfinding.storage``)."""
    from .storage import status
    report = status()
    if not report.get("available"):
        log.warning("road data storage unavailable: %s", report.get("error"))
    return {"configured": report.get("configured"), "available": report.get("available"),
            "free_gb": report.get("free_gb"), "stores_mb": report.get("stores", {})}


@router.get("/routing/status")
def routing_status(engine: RoutingEngine = Depends(get_engine)):
    """Service health. Public-safe: no filesystem paths, file names or error text."""
    registry = getattr(engine, "registry", None)
    try:
        regions = registry.available() if registry else []
    except StorageUnavailableError as error:
        log.warning("road data storage unavailable: %s", error)
        regions, err = [], "storage_unavailable"
    else:
        err = None
    return {"api_version": API_VERSION, "engine": ENGINE_VERSION, "regions": regions, "storage_error": err,
            "algorithms": list(ALGORITHM_REGISTRY.supported),
            "storage": _public_storage() if registry else None, "exposure_models": sorted(EXPOSURE_MODELS),
            "synthetic_exposure_models": sorted(k for k, (_, syn) in EXPOSURE_MODELS.items() if syn),
            "default_exposure_model": default_exposure_model(), "synthetic_exposure_allowed": synthetic_allowed(),
            "plans": _slots.snapshot(),
            "graph_cache": {"size": len(engine.cache._graphs), "capacity": engine.cache.capacity,
                            "hits": engine.cache.hits, "misses": engine.cache.misses}}
