"""HTTP API for the routing engine: ``POST /api/v1/optimize-route`` and friends.

Mounted by ``main.py`` next to the prototype endpoints, which are unchanged.

Exposure models are pluggable by name (``register_exposure_model``). Built in:

``synthetic``      fog patches given in the request (``SyntheticFogExposure``);
                   no patches means no fog. For demos and tests only.
``mock_provider``  the same patches served through ``MockFogProvider`` and the
                   batched ``PredictionExposureEvaluator``, exercising the path
                   a real forecast provider will take.

``main.py`` adds ``open_meteo`` (see ``environment``): a real weather forecast,
scored with heuristic fog indices.

Every response says which model produced exposure and whether it is
synthetic: at the top level (``synthetic_exposure``), on each route's
exposure and in the warnings. Synthetic-ness is read from the evaluator
itself as well as from the registration, so a mock wrapped under another
name is still flagged. ``FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=0`` rejects
synthetic models outright, and is the default: demos and tests opt in with 1.
``FOGROUTE_DEFAULT_EXPOSURE_MODEL`` (default ``open_meteo``) picks the model used
when a request names none. A model that fails leaves exposure unknown; another
model never stands in for it. Exposure is an uncalibrated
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
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Callable, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import anyio
from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field, field_validator, model_validator

from .algorithms import ALGORITHM_REGISTRY
from .corridor import CoverageError, GraphTooLargeError
from .costs import DetourBounds, ObjectiveWeights
from .alternatives import overlap
from .explain import choices, fog_stretches, recommendation
from .visibility import BANDS as VISIBILITY_BANDS
from .visibility import LOW_VISIBILITY_M, STATION_FOG_LIKELY, fog_probability_severity
from .visibility import band as band_of
from .visibility import describe as visibility_scale_json
from .visibility import severity as fog_severity
from .forecast import ExposureEvaluator, FogZone, SyntheticFogExposure
from .optimizer import PlanCancelled, RouteRequest, RoutingEngine, RoutePlan, forecast_margin
from .geo import edge_profile, haversine_m, point_at
from .prediction import MockFogProvider, PredictionExposureEvaluator
from .schemas import Closure, Coordinate, VehicleProfile
from .storage import StorageUnavailableError
from .traversal import route_geometry

API_VERSION = "1"
ENGINE_VERSION = "fogroute-pathfinding/0.8"
DISCLAIMER = ("Advisory comparison of predicted fog exposure. Exposure is an uncalibrated score, not a "
              "probability of fog or of an accident; no route is guaranteed safe. ETAs are free-flow "
              "estimates without live traffic or closures.")
SLOWED_DISCLAIMER = DISCLAIMER.replace(
    "ETAs are free-flow estimates", "ETAs assume free-flow speeds, reduced where low visibility is forecast "
    "(a design assumption, not measured driving speeds),")
GRACE_S = 10.0
PREWARM_TIMEOUT_S = 120.0
MAX_CONCURRENT = int(os.environ.get("FOGROUTE_MAX_CONCURRENT_PLANS", "2"))
# Longest trip planned in one search, straight-line distance between the ends.
# Chosen from memory measurements on the 2 GB task (docs/fog-routing.md, "Trip
# size limit"): every trip under it stayed below 0.9 GB; longer ones reach the
# size at which a fog-aware search can exhaust memory. Refused before any road
# or forecast is loaded.
MAX_TRIP_KM = float(os.environ.get("FOGROUTE_MAX_TRIP_KM", "1000"))
# A trip longer than this plans alone, holding every plan slot: with another plan
# beside it the 2 GB task ran out of memory in a burst test. Shorter trips still
# run MAX_CONCURRENT at a time.
LONG_TRIP_KM = float(os.environ.get("FOGROUTE_LONG_TRIP_KM", "500"))
SYNTHETIC_WARNING = "exposure is SYNTHETIC test data, not a forecast"
STALE_WARNING = "STALE forecast: the latest one could not be loaded, so an older one is shown and nothing is recommended by it"
QUOTA_WARNING = "weather forecast allowance used up for now: forecasts that were not loaded before stay unknown"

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
    model: str | None = Field(default=None, description="default: FOGROUTE_DEFAULT_EXPOSURE_MODEL or open_meteo")
    patches: list[FogPatch] = Field(default_factory=list, max_length=100)
    coverage_hours: float | None = Field(default=None, gt=0, le=240,
                                         description="forecast valid from the earliest departure for this long")
    scenario: str | None = Field(default=None, max_length=8,
                                 description="demo_scenario only: which simulated scenario (see /demo/scenarios)")
    scenario_visibility_m: float | None = Field(default=None, gt=0, le=20_000,
                                                description="demo_scenario only: replace the scenario's fog visibility")
    scenario_snapshot: bool = Field(default=False, description="demo_scenario only: freeze the fog as it is at "
                                    "departure, as a router without forecasts would see it")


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
    max_routes: int | None = Field(default=None, ge=1, le=10,
                                   description="most routes to return; the best ones on different roads stay")
    pareto: bool = False
    time_budget_s: float = Field(default=30.0, ge=1, le=120)
    time_resolution_s: float = Field(default=60.0, ge=0, le=900, description="arrival-time bucket of the search;"
                                     " when omitted, a model with a coarse forecast may use a wider one")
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
    algorithm: Literal["time_dependent_astar", "time_dependent", "astar"] = Field(
        default="time_dependent_astar", description="one algorithm serves requests; the other names are aliases")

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


EXPOSURE_MODELS: dict[str, tuple[ExposureFactory, bool]] = {
    "synthetic": (_synthetic, True),
    "mock_provider": (_mock_provider, True),
}

# Travel-time hooks of exposure models that also change speeds: (base, exposure) -> provider.
TRAVEL_TIME_HOOKS: dict[str, Callable] = {}
# What each hook's speeds rest on, for provenance (``speed.*.describe`` and the fog-risk basis).
SPEED_MODELS: dict[str, dict] = {}


def register_exposure_model(name: str, factory: ExposureFactory, *, synthetic: bool = False,
                            travel_time: Callable | None = None) -> None:
    """Make an exposure model selectable by ``exposure.model`` (e.g. the fog team's).

    ``synthetic=False`` is a claim that the model is a real forecast; an
    evaluator or provider marked ``synthetic`` is flagged regardless.
    ``travel_time(base, exposure)`` may wrap the region's travel times, for
    models whose forecast also slows traffic; by default speeds are free flow."""
    EXPOSURE_MODELS[name] = (factory, synthetic)
    SPEED_MODELS.pop(name, None)
    if travel_time is None:
        TRAVEL_TIME_HOOKS.pop(name, None)
    else:
        TRAVEL_TIME_HOOKS[name] = travel_time
        described = getattr(travel_time, "describe", None)
        if described is not None:
            SPEED_MODELS[name] = described()


def _env_flag(name: str, default: bool) -> bool:
    from .storage import load_env_file
    load_env_file()
    value = os.environ.get(name, "").strip().lower()
    return default if not value else value not in ("0", "false", "no", "off")


def default_exposure_model() -> str:
    from .storage import load_env_file
    load_env_file()
    return os.environ.get("FOGROUTE_DEFAULT_EXPOSURE_MODEL", "").strip() or "open_meteo"


def synthetic_allowed() -> bool:
    return _env_flag("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE", False)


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

    def acquire(self, cancel: threading.Event, weight: int = 1) -> bool:
        """Wait for ``weight`` free slots (at most ``capacity``)."""
        weight = min(max(1, weight), self.capacity)
        with self._cond:
            self.waiting += 1
            try:
                while self.running + weight > self.capacity:
                    if cancel.is_set():
                        return False
                    self._cond.wait(0.05)
                if cancel.is_set():
                    return False
                self.running += weight
                return True
            finally:
                self.waiting -= 1

    def release(self, weight: int = 1) -> None:
        weight = min(max(1, weight), self.capacity)
        with self._cond:
            self.running -= weight
            self._cond.notify_all()

    def snapshot(self) -> dict:
        with self._cond:
            return {"running": self.running, "waiting": self.waiting, "capacity": self.capacity}


_slots = PlanSlots(MAX_CONCURRENT)


def is_long_trip(origin: Coordinate, destination: Coordinate) -> bool:
    return haversine_m(origin, destination) > LONG_TRIP_KM * 1000.0


def _return_free_memory() -> None:
    """Give memory freed by a plan back to the system (glibc keeps it otherwise:
    about 0.4 GB after a few long plans). Linux only; elsewhere nothing happens."""
    try:
        import ctypes
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError):
        pass


def _in_slot(work: Callable[[threading.Event], object], cancel: threading.Event, long: bool = False):
    weight = _slots.capacity if long else 1  # a long trip plans alone
    if not _slots.acquire(cancel, weight):
        raise PlanCancelled("cancelled while waiting for a slot")
    try:
        return work(cancel)
    finally:
        _slots.release(weight)
        _return_free_memory()


async def _run_limited(work: Callable[[threading.Event], object], timeout_s: float, *, long: bool = False):
    """Run ``work(cancel)`` in a worker thread holding a plan slot; 504 on timeout.

    On timeout or client disconnect the cancel event is set: a queued call
    never starts, a running plan stops at its next cancellation check."""
    cancel = threading.Event()
    try:
        with anyio.fail_after(timeout_s):
            return await anyio.to_thread.run_sync(_in_slot, work, cancel, long, abandon_on_cancel=True)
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
            from .travel_time import FreeFlowTravelTime

            configs = load_regions()
            registry = RegionRegistry(configs)

            def travel_time(provider):
                config = configs.get(getattr(provider, "region", None))
                return FreeFlowTravelTime(config.default_speeds_kph if config else None)

            _engine = RoutingEngine(registry.select, travel_time=travel_time,
                                    cache_size=int(os.environ.get("FOGROUTE_GRAPH_CACHE", "3")),
                                    # about 0.25 GB of road graphs kept between requests on the 2 GB task
                                    cache_edges=int(os.environ.get("FOGROUTE_GRAPH_CACHE_EDGES", "300000")))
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


# Visibility bands for display. 1,000 m is the meteorological limit of fog; the
# others are policy choices, not accident risks.
def visibility_band(visibility_m: float | None) -> str:
    """The band id of ``pathfinding.visibility`` (IMD fog categories), or ``unknown``."""
    found = band_of(visibility_m)
    return "unknown" if found is None else found.id


def _fog_probability(prediction) -> float | None:
    """The station model's P(visibility < 1 km); it predicts no visibility."""
    if prediction is None or prediction.coverage != "model_prediction" or prediction.risk_score is None:
        return None
    return min(1.0, max(0.0, prediction.risk_score / 100.0))


def _prediction_band(prediction) -> str:
    """The band a prediction falls in. The station model only says how likely
    visibility under 1 km is, not how far under: likely (p >= 0.5) is shown as
    shallow fog, the least of the fog bands, and anything else as clear."""
    if prediction is None:
        return "unknown"
    if prediction.visibility_m is not None:
        return visibility_band(prediction.visibility_m)
    p = _fog_probability(prediction)
    if p is None:
        return "unknown"
    return "shallow" if p >= STATION_FOG_LIKELY else "clear"


def _fog_rate(prediction) -> float | None:
    """Fog-risk seconds per second driven for one point forecast (``visibility.severity``)."""
    if prediction is None:
        return None
    rate = fog_severity(prediction.visibility_m)
    if rate is None and prediction.coverage == "model_prediction" and prediction.risk_score is not None:
        rate = fog_probability_severity(prediction.risk_score / 100.0)
    return rate


def _point_forecasts(plan: RoutePlan, evaluation, exposure) -> list | None:
    """Per traversal, the point forecast at its middle when the vehicle is there
    (``None`` where unknown); ``None`` for models without any (``synthetic``)."""
    lookup = getattr(exposure, "prediction", None)
    if lookup is None:
        return None
    covered = exposure.coverage()
    out = []
    for t in evaluation.traversals:
        edge = plan.graph.edges[t.edge_id]
        middle = t.entry_time + (t.exit_time - t.entry_time) / 2
        p = None
        if covered is None or covered[0] <= middle <= covered[1]:
            p = lookup(point_at(edge.geometry, edge_profile(edge.geometry), (t.start_fraction + t.end_fraction) / 2),
                       middle)
        out.append(p if p is not None and p.status == "ok" else None)
    return out


def _forecasts(evaluation, points: list, zone) -> list[dict]:
    out = []
    for t, p in zip(evaluation.traversals, points):
        out.append({
            "effective_speed_kmh": _round(3.6 * t.length_m / t.duration_s, 1) if t.duration_s else None,
            "predicted_visibility_m": _round(p.visibility_m, 0) if p else None,
            "fog_score": _round(p.risk_score, 1) if p else None,
            "visibility_band": _prediction_band(p),
            "fog_probability": _round(_fog_probability(p), 2),
            "fog_risk_rate": _round(_fog_rate(p), 3),
            "data_source": p.source if p else None,
            "data_valid_time": _iso(p.valid_time, zone) if p else None,
        })
    return out


def _problem_json(problem, zone) -> dict | None:
    """Why some of the forecast is old or missing, and when asking again may help."""
    if problem is None:
        return None
    retry = None if problem.retry_at is None else datetime.fromtimestamp(math.ceil(problem.retry_at), timezone.utc)
    return {"reason": problem.reason, "retry_at": _iso(retry, zone)}


def _forecast_json(exposure, zone) -> dict | None:
    """Where the fog data comes from and how old it is; ``None`` without a forecast."""
    ask = getattr(exposure, "freshness", None)
    known = ask() if ask is not None else None
    if known is None:
        return None
    covered = exposure.coverage()
    return {"provider": known["provider"], "weather_model": known["weather_model"],
            "retrieved_at": _iso(known["retrieved_at"], zone), "age_s": _round(known["age_s"], 0),
            "model_run": _iso(known.get("model_run"), zone),
            "stale": known["stale"], "missing_share": _round(known["missing_share"], 3),
            "problem": _problem_json(known.get("problem"), zone),
            "valid_from": _iso(covered[0], zone), "valid_to": _iso(covered[1], zone)}


BAND_ORDER = ("unknown",) + tuple(b.id for b in VISIBILITY_BANDS)  # by concern; unknown least


def _fog_summary(forecasts: list[dict], traversals) -> dict:
    """What the driver meets along one route: least visibility, worst band,
    time spent below 1 km, and where low visibility first begins."""
    visible = [f["predicted_visibility_m"] for f in forecasts if f["predicted_visibility_m"] is not None]
    bands = [f["visibility_band"] for f in forecasts]
    rates = [f["fog_risk_rate"] for f in forecasts if f["fog_risk_rate"] is not None]
    low_s = dense_s = unknown_s = 0.0
    first_low = None
    driven_s = driven_m = 0.0
    for f, t in zip(forecasts, traversals):
        v = f["predicted_visibility_m"]
        if v is None:
            unknown_s += t.duration_s
        elif v < LOW_VISIBILITY_M:
            low_s += t.duration_s
            if v < 200:
                dense_s += t.duration_s
            if first_low is None:
                first_low = {"after_s": _round(driven_s), "after_m": _round(driven_m), "visibility_m": v,
                             "band": f["visibility_band"], "at": f["data_valid_time"]}
        driven_s += t.duration_s
        driven_m += t.length_m
    known = [b for b in bands if b != "unknown"]
    return {"minimum_visibility_m": min(visible, default=None),
            "worst_band": max(known, key=BAND_ORDER.index) if known else "unknown",
            "low_visibility_s": _round(low_s), "dense_fog_s": _round(dense_s), "unknown_s": _round(unknown_s),
            "peak_fog_risk_rate": _round(max(rates, default=None), 3),
            "first_low_visibility": first_low,
            "low_visibility_segments": sum(b not in ("clear", "unknown") for b in bands),
            "unknown_segments": bands.count("unknown")}


def _cost_breakdown(objective, scales, weights) -> dict | None:
    """Each term of J in equivalent seconds of driving (J x T_ref), so the
    recommended route's lead can be read as minutes."""
    if scales is None:
        return None
    t_ref = scales.time_s
    seconds = lambda x: None if x is None else _round(x * t_ref, 1)
    return {"time_s": seconds(objective.time), "distance_s": seconds(objective.distance),
            "fog_s": seconds(objective.exposure), "total_s": seconds(objective.value),
            "fog_weight": _round(weights.exposure / weights.time, 3) if weights.time else None}


def _route_json(index, scored, plan: RoutePlan, zone, include_geometry, include_segments, base, synthetic, exposure,
                stale: bool, plan_weights=None):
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
        # Seconds the forecast fog adds to the drive (visibility-dependent speeds); 0 at free flow.
        "fog_delay_s": _round(max(0.0, m.drive_s - ev.free_flow_s)) if ev.free_flow_s is not None else None,
        "total_s": _round(m.total_s),
        "length_m": _round(m.length_m),
        "exposure": {"value": _round(m.exposure, 2), "status": m.exposure_status, "units": ev.exposure_units,
                     "synthetic": synthetic},
        "objective": {"value": _round(scored.objective.value, 4), "time": _round(scored.objective.time, 4),
                      "distance": _round(scored.objective.distance, 4),
                      "exposure": _round(scored.objective.exposure, 4), "rankable": scored.objective.rankable and not stale},
        "cost_breakdown": _cost_breakdown(scored.objective, plan.scales, plan_weights),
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
    points = _point_forecasts(plan, ev, exposure)
    forecasts = None if points is None else _forecasts(ev, points, zone)
    if forecasts is not None:
        out["fog_summary"] = _fog_summary(forecasts, ev.traversals)
    offsets: list[int] = []
    if include_geometry or include_segments:
        line = route_geometry(plan.graph, cand.path, offsets)
        if include_geometry:
            out["geometry"] = [[round(p.lat, 6), round(p.lon, 6)] for p in line]
    out["fog_stretches"] = fog_stretches(plan.graph, ev, points, offsets, synthetic=synthetic, stale=stale,
                                         iso=lambda t: _iso(t, zone))
    if include_segments:
        segments = []
        for k, (t, start_index) in enumerate(zip(ev.traversals, offsets)):
            edge = plan.graph.edges[t.edge_id]
            segments.append({
                "edge": list(t.edge_id), "way_ids": list(edge.way_ids), "road_class": edge.road_class,
                "name": edge.tags.get("name"), "entry": _iso(t.entry_time, zone), "exit": _iso(t.exit_time, zone),
                "length_m": _round(t.length_m), "duration_s": _round(t.duration_s, 2),
                "free_flow_s": _round(t.free_flow_s, 2) if t.free_flow_s is not None else None,
                "exposure": _round(t.exposure.cost, 3), "exposure_status": t.exposure.status,
                "geometry_start": start_index,
                **(forecasts[k] if forecasts is not None else {}),
            })
        out["segments"] = segments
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
        "optimised": d.status == "ok",
        "status": d.status,
        "best": option(d.best) if d.best else None,
        "leave_now": option(d.leave_now) if d.leave_now else None,
        "options": [option(o) for o in d.options],
        "frontier": [option(o) for o in d.frontier],
        "stats": d.stats.__dict__,
    }


def _compare(routes: list[dict], plan: RoutePlan, recommended: str | None) -> None:
    """What every other route costs and gains against the recommended one, in place."""
    if recommended is None:
        return
    best = plan.routes[int(recommended[1:])].candidate
    for out, scored in zip(routes, plan.routes):
        m, b = scored.candidate.metrics, best.metrics
        if scored.candidate is best:
            continue
        change = None if m.exposure is None or b.exposure is None else m.exposure - b.exposure
        out["vs_recommended"] = {
            "extra_drive_s": _round(m.drive_s - b.drive_s), "extra_m": _round(m.length_m - b.length_m),
            "exposure_change": _round(change, 2),
            "exposure_change_ratio": _round(change / b.exposure, 3) if change is not None and b.exposure else None,
            "shared_road_ratio": _round(overlap(scored.candidate.evaluation, best.evaluation), 3)}
        mine, theirs = out.get("cost_breakdown"), routes[int(recommended[1:])].get("cost_breakdown")
        if mine and theirs and mine["total_s"] is not None and theirs["total_s"] is not None:
            out["vs_recommended"]["extra_cost_s"] = _round(mine["total_s"] - theirs["total_s"], 1)
            out["vs_recommended"]["break_even_fog_weight"] = _break_even(mine, theirs, out, routes[int(recommended[1:])])


def _objective_json(p, exposure) -> dict:
    """The objective this answer ranked by, stated so a client can show it."""
    time_units = bool(getattr(exposure, "time_units", False))
    lam = p.exposure_weight / p.time_weight if p.time_weight else None
    return {
        "formula": ("cost = travel time + fog weight x fog-risk seconds" if time_units else
                    "J = w_T x T/T_ref + w_D x D/D_ref + w_R x R/R_ref"),
        "fog_weight": _round(lam, 3), "time_weight": p.time_weight, "distance_weight": p.distance_weight,
        "exposure_weight": p.exposure_weight, "fog_risk_on_time_scale": time_units,
        "visibility_scale": visibility_scale_json() if time_units else None,
    }


def _plain_cost(cost: dict) -> float:
    """The cost terms that do not depend on the fog weight."""
    return (cost["time_s"] or 0.0) + (cost["distance_s"] or 0.0)


def _break_even(mine: dict, theirs: dict, route: dict, best: dict) -> float | None:
    """The fog weight at which ``route`` and the recommended one cost the same,
    or ``None`` if no positive weight makes them tie (one is better on both)."""
    r_mine, r_best = route["exposure"]["value"], best["exposure"]["value"]
    if r_mine is None or r_best is None or r_mine == r_best:
        return None
    weight = (_plain_cost(mine) - _plain_cost(theirs)) / (r_best - r_mine)
    return _round(weight, 3) if weight > 0 else None


SENSITIVITY_WEIGHTS = (0.0, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0)


def _sensitivity(routes: list[dict], exposure, time_weight: float) -> list[dict] | None:
    """Which of these routes would win at other fog weights (lambda = fog weight
    / time weight). Exact for these routes: the objective is linear in lambda.
    Only for fog-risk seconds, which share the travel-time scale."""
    if not getattr(exposure, "time_units", False) or not time_weight:
        return None
    ranked = [r for r in routes if r.get("cost_breakdown") and r["exposure"]["value"] is not None
              and r["objective"]["rankable"] and "leave_now" not in r["roles"]]
    if not ranked:
        return None
    rows = []
    for weight in SENSITIVITY_WEIGHTS:
        costs = {r["id"]: _plain_cost(r["cost_breakdown"]) + weight * time_weight * r["exposure"]["value"]
                 for r in ranked}
        rows.append({"fog_weight": weight, "winner": min(costs, key=lambda k: (costs[k], k)),
                     "costs_s": {k: _round(v, 1) for k, v in costs.items()}})
    return rows


def _coverage_json(plan: RoutePlan, routes: list[dict], recommended: str | None, synthetic: bool,
                   forecast: dict | None, exposure) -> dict:
    """Roads and forecast separately: having the one says nothing about the other."""
    meta = plan.graph.metadata if plan.graph is not None else {}
    shown = next((r for r in routes if r["id"] == recommended), routes[0] if routes else None)
    unknown = None
    if synthetic:
        status = "synthetic"
    elif shown is not None:
        stretches = shown["fog_stretches"]
        unknown = sum(s["end_m"] - s["start_m"] for s in stretches if s["level"] == "unknown")
        length = sum(s["end_m"] - s["start_m"] for s in stretches)
        status = "full" if unknown <= 0 else "none" if unknown >= 0.999 * length else "partial"
    elif forecast is None:
        status = "not_loaded"
    else:
        status = "none" if forecast["missing_share"] >= 1 else "partial" if forecast["missing_share"] > 0 else "full"
    return {"roads": {"status": "connected" if routes else plan.status, "region": plan.region,
                      "osm_timestamp": meta.get("osm_timestamp")},
            "forecast": {"status": status, "unknown_m": _round(unknown),
                         "grid_deg": getattr(exposure, "cell_deg", None),
                         "valid_to": forecast["valid_to"] if forecast else None}}


def plan_response(plan: RoutePlan, request: OptimizeRouteRequest, exposure: ExposureEvaluator, synthetic: bool,
                  zone, start: datetime, model: str, resolution_s: float) -> dict:
    opts = request.options
    routes = []
    base = next((r for r in plan.routes if "fastest" in r.roles), None)
    forecast = _forecast_json(exposure, zone)
    stale = bool(forecast and forecast["stale"])
    for i, scored in enumerate(plan.routes):
        routes.append(_route_json(i, scored, plan, zone, opts.include_geometry, opts.include_segments,
                                  base if scored is not base else None, synthetic, exposure, stale,
                                  plan_weights=to_weights(request.preferences)))
    chosen = [r for r, s in zip(routes, plan.routes) if "leave_now" not in s.roles]
    rankable = [r for r in chosen if r["objective"]["rankable"]]
    recommended = min(rankable, key=lambda r: r["objective"]["value"])["id"] if rankable else None
    _compare(routes, plan, recommended)
    sensitivity = _sensitivity(routes, exposure, request.preferences.time_weight)
    scenario = getattr(exposure, "scenario_info", None)
    graph_meta = plan.graph.metadata if plan.graph is not None else {}
    alternatives = plan.alternatives
    travel_time = plan.routes[0].candidate.evaluation.travel_time_source if plan.routes else None
    slowed = (travel_time or "").startswith("visibility_adjusted")
    return {
        "api_version": API_VERSION,
        "status": plan.status,
        "synthetic_exposure": synthetic,
        "region": plan.region,
        "timezone": str(zone),
        "requested_departure": _iso(start, zone),
        "departure": _iso(plan.departure, zone),
        "recommended": recommended,
        "recommendation": recommendation(plan, None if recommended is None else int(recommended[1:]), forecast,
                                         slowed, resolution_s, lambda t: _iso(t, zone))
        if routes else None,
        "forecast": forecast,
        "coverage": _coverage_json(plan, routes, recommended, synthetic, forecast, exposure),
        "routes": routes,
        "departure_optimisation": _departure_json(plan, zone),
        "choices": choices(alternatives, request.preferences.max_extra_minutes),
        "rejected": [{"role": r.role, "reason": r.reason} for r in alternatives.rejected] if alternatives else [],
        "scales": plan.scales.__dict__ if plan.scales else None,
        "objective": _objective_json(request.preferences, exposure),
        "weight_sensitivity": sensitivity,
        **({"scenario": scenario} if scenario else {}),
        "horizon_s": _round(alternatives.horizon_s) if alternatives else None,
        "provenance": {
            "engine": ENGINE_VERSION,
            "algorithm": ALGORITHM_REGISTRY.resolve(request.algorithm).name,
            "graph": {k: graph_meta.get(k) for k in ("source", "region", "osm_timestamp", "built_at")},
            "corridor": plan.graph_info.get("corridor"),
            "travel_time": travel_time or "free_flow_estimate",
            **({"speed_model": SPEED_MODELS.get(model)} if slowed and SPEED_MODELS.get(model) else {}),
            "exposure": {"model": model, "source": exposure.source, "units": exposure.units,
                         "synthetic": synthetic, "calibrated_probability": False,
                         "grid_deg": getattr(exposure, "cell_deg", None)},
        },
        "graph": {k: v for k, v in plan.graph_info.items() if k != "corridor"},
        "timings": plan.timings,
        "warnings": list(plan.warnings) + ([SYNTHETIC_WARNING] if synthetic else []) + ([STALE_WARNING] if stale else [])
        + ([QUOTA_WARNING] if forecast and (forecast["problem"] or {}).get("reason") == "quota_exhausted" else []),
        "disclaimer": SLOWED_DISCLAIMER if slowed else DISCLAIMER,
    }


def to_engine_request(body: OptimizeRouteRequest, start: datetime) -> RouteRequest:
    p = body.preferences
    closures = tuple(Closure(way_ids=frozenset(c.way_ids), node_ids=frozenset(c.node_ids), start=c.start,
                             end=c.end, reason=c.reason) for c in body.closures)
    o = body.options
    return RouteRequest(
        origin=body.origin.coordinate(), destination=body.destination.coordinate(), departure=start,
        latest_departure=body.latest_departure, arrival_deadline=body.arrival_deadline,
        weights=to_weights(p),
        detour=DetourBounds(p.max_extra_minutes * 60 if p.max_extra_minutes is not None else None,
                            p.max_extra_ratio),
        wait_weight=p.wait_weight, exposure_ref=p.exposure_ref,
        profile=VehicleProfile(**body.vehicle.model_dump()), closures=closures,
        extra_alternatives=o.alternatives, max_routes=o.max_routes, pareto=o.pareto, time_resolution_s=o.time_resolution_s,
        departure_step_s=o.departure_step_minutes * 60, departure_refine_s=o.departure_refine_minutes * 60,
        max_departure_searches=o.max_departure_searches, time_budget_s=o.time_budget_s)


def _coverage_http(error: CoverageError) -> HTTPException:
    """422 saying which point is the problem: ``outside_india`` or ``outside_coverage``."""
    detail = {"code": getattr(error, "code", "outside_coverage"), "message": public_message(str(error))}
    if getattr(error, "points", None):
        detail["points"] = error.points
    if getattr(error, "regions", None):
        detail["coverage"] = error.regions
    return HTTPException(422, detail)


def to_weights(p) -> ObjectiveWeights:
    return ObjectiveWeights(p.time_weight, p.distance_weight, p.exposure_weight)


# Synthetic models allowed even when FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE is off: a
# named simulation of a fixed trip, flagged as such in every response.
LABELLED_SIMULATIONS = frozenset({"demo_scenario"})
SCENARIO_TRIP_TOLERANCE_M = 3_000.0


def _check_scenario_trip(scenario, body) -> None:
    """A scenario's fog belongs to its own trip; anywhere else it would mean nothing."""
    from .geo import haversine_m
    for name, asked, fixed in (("origin", body.origin, scenario.origin),
                               ("destination", body.destination, scenario.destination)):
        if haversine_m(asked.coordinate(), Coordinate(*fixed)) > SCENARIO_TRIP_TOLERANCE_M:
            raise HTTPException(422, {"code": "invalid_request",
                                      "message": f"scenario {scenario.id} is for {scenario.origin_name} to "
                                                 f"{scenario.destination_name}; the {name} does not match"})


def _synthetic_refused(model: str) -> HTTPException:
    return HTTPException(422, {"code": "synthetic_exposure_disabled",
                               "message": f"exposure model {model!r} is synthetic, and synthetic exposure is"
                                          " disabled on this server"})


def check_trip_size(origin: Coordinate, destination: Coordinate) -> None:
    """Refuse a trip longer than ``MAX_TRIP_KM`` before any work is done.

    Uses the code ``graph_too_large`` that clients already show as "too long to
    plan"; ``distance_km`` and ``limit_km`` say by how much."""
    km = haversine_m(origin, destination) / 1000.0
    if km > MAX_TRIP_KM:
        raise HTTPException(422, {
            "code": "graph_too_large", "reason": "trip_too_long",
            "distance_km": round(km), "limit_km": round(MAX_TRIP_KM),
            "message": (f"This trip is {km:,.0f} km in a straight line; FogRoute plans trips of up to "
                        f"{MAX_TRIP_KM:,.0f} km in one search. Plan it in stages, through a town on the way."),
        })


def optimize(body: OptimizeRouteRequest, engine: RoutingEngine, cancel: threading.Event | None = None) -> dict:
    """Synchronous core of the endpoint (also usable without HTTP)."""
    check_trip_size(body.origin.coordinate(), body.destination.coordinate())
    model = body.exposure.model or default_exposure_model()
    if model not in EXPOSURE_MODELS:
        raise HTTPException(422, {"code": "unknown_exposure_model",
                                  "message": f"unknown exposure model {model!r}; available: {sorted(EXPOSURE_MODELS)}"})
    factory, registered_synthetic = EXPOSURE_MODELS[model]
    if registered_synthetic and not synthetic_allowed() and model not in LABELLED_SIMULATIONS:
        raise _synthetic_refused(model)
    start = (body.departure_time or datetime.now(timezone.utc)).astimezone(timezone.utc)
    exposure = factory(body.exposure, start)
    scenario = getattr(exposure, "scenario", None)
    if scenario is not None:
        _check_scenario_trip(scenario, body)
    synthetic = registered_synthetic or is_synthetic(exposure)
    if synthetic and not registered_synthetic:
        log.warning("exposure model %r is registered as real but returned a synthetic evaluator", model)
        if not synthetic_allowed():
            raise _synthetic_refused(model)
    try:
        request = to_engine_request(body, start)
        suggested = getattr(exposure, "suggested_resolution_s", None)
        if suggested and "time_resolution_s" not in body.options.model_fields_set:
            request = replace(request, time_resolution_s=suggested)
        hook = TRAVEL_TIME_HOOKS.get(model)
        plan = engine.plan(request, exposure, cancel=cancel, **({"travel_time": hook} if hook else {}))
    except CoverageError as error:
        raise _coverage_http(error) from error
    except GraphTooLargeError as error:
        raise HTTPException(422, {"code": "graph_too_large", "message": public_message(str(error))}) from error
    except StorageUnavailableError as error:
        raise _storage_error(error) from error
    except ValueError as error:
        raise HTTPException(422, {"code": "invalid_request", "message": public_message(str(error))}) from error
    zone_name = body.timezone or getattr(engine, "region_timezones", {}).get(plan.region) or "UTC"
    return plan_response(plan, body, exposure, synthetic, ZoneInfo(zone_name), start, model,
                         request.time_resolution_s)


@router.post("/optimize-route")
async def optimize_route(body: OptimizeRouteRequest, engine: RoutingEngine = Depends(get_engine)):
    """Fog-aware route alternatives and, given a window, the best departure time."""
    return await _run_limited(lambda cancel: optimize(body, engine, cancel),
                              body.options.time_budget_s + GRACE_S,
                              long=is_long_trip(body.origin.coordinate(), body.destination.coordinate()))


class PrewarmIn(BaseModel):
    origin: Point
    destination: Point
    departure_time: AwareDatetime | None = Field(default=None, description="also load the fog forecast for this time")
    latest_departure: AwareDatetime | None = None

    @model_validator(mode="after")
    def _check(self):
        if self.latest_departure is not None and (self.departure_time is None
                                                  or self.latest_departure < self.departure_time):
            raise ValueError("latest_departure needs a departure_time before it")
        return self


def _prewarm_forecast(body: PrewarmIn, graph, cancel: threading.Event) -> dict | None:
    """Download what a request for this journey would; ``None`` without a forecast model."""
    factory, synthetic = EXPOSURE_MODELS.get(default_exposure_model(), (None, True))
    if factory is None or synthetic:
        return None
    start = body.departure_time.astimezone(timezone.utc)
    exposure = factory(ExposureSpec(), start)
    if not isinstance(exposure, PredictionExposureEvaluator):
        return None
    margin = forecast_margin(body.origin.coordinate(), body.destination.coordinate())
    from services.weather_quota import spending_for
    with spending_for("prewarm"):  # leaves part of the allowance to people waiting for a route
        exposure.prepare(graph, start, (body.latest_departure or start) + margin, stop=cancel.is_set)
    return _forecast_json(exposure, timezone.utc)


@router.post("/routing/prewarm")
async def prewarm(body: PrewarmIn, engine: RoutingEngine = Depends(get_engine)):
    """Load (and cache) the corridor graph for a journey ahead of requests, and
    with a ``departure_time`` the fog forecast its roads need."""
    check_trip_size(body.origin.coordinate(), body.destination.coordinate())

    def run(cancel):
        from .feasibility import FeasibilityPolicy
        provider = engine.select_provider(body.origin.coordinate(), body.destination.coordinate())
        graph, info, connected = engine._graph(provider, body.origin.coordinate(), body.destination.coordinate(),
                                           FeasibilityPolicy(), None, 250.0)
        return {**{k: v for k, v in info.items() if k not in ("corridor", "probe")}, "connected": connected,
                "forecast": _prewarm_forecast(body, graph, cancel) if body.departure_time and connected else None}
    try:
        return await _run_limited(run, PREWARM_TIMEOUT_S,
                                  long=is_long_trip(body.origin.coordinate(), body.destination.coordinate()))
    except CoverageError as error:
        raise _coverage_http(error) from error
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


def _weather_calls() -> dict | None:
    """What is left of the weather service's allowance; ``None`` if this server uses no forecast."""
    if EXPOSURE_MODELS.get(default_exposure_model(), (None, True))[1]:
        return None
    from services.weather_api import quota_status
    known = quota_status()
    if known is not None:
        for name in ("resets_at", "refused_by_service_until"):
            known[name] = known[name] and _iso(datetime.fromtimestamp(known[name], timezone.utc), timezone.utc)
    return known


@router.get("/demo/scenarios")
def demo_scenarios():
    """The simulated fog scenarios (``demo_scenario``). Not forecasts."""
    from .scenarios import MODEL_NAME, catalogue
    return {"model": MODEL_NAME, "simulated": True, "available": MODEL_NAME in EXPOSURE_MODELS,
            "scenarios": catalogue(), "visibility_scale": visibility_scale_json()}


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
            "plans": _slots.snapshot(), "weather_calls": _weather_calls(),
            "graph_cache": {"size": len(engine.cache._graphs), "capacity": engine.cache.capacity,
                            "hits": engine.cache.hits, "misses": engine.cache.misses}}
