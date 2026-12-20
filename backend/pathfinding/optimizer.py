"""Route planning for one request: region, corridor graph, departure and alternatives.

``RoutingEngine.plan`` ties the pieces together:

1. Pick the built region covering both ends; load a corridor graph (cached),
   widening the corridor while no feasible connection exists.
2. With a departure window, ``departure.optimise_departure`` chooses when to
   leave (coarse-to-fine, single-objective searches only).
3. ``alternatives.generate_alternatives`` builds fastest, lowest-exposure,
   balanced, shortest and diverse candidates at the chosen departure.
4. Every route is scored with one J (fixed reference scales, waiting
   priced by ``wait_weight``) so leaving now and leaving later compare.

The engine never imports the fog model: the caller passes an
``ExposureEvaluator`` and, optionally, a ``travel_time`` hook that wraps the
region's free-flow speeds (for example to slow down in predicted fog). An
evaluator with ``prepare`` loads its forecast for the whole corridor before
the first search, so searches never wait on the network. Work is bounded by ``time_budget_s``: searches get
what is left and report truncation; graph loading is bounded by the
store's segment cap instead. A ``cancel`` event (``plan(..., cancel=)``)
stops the plan cooperatively: searches stop at their next deadline check
and the plan raises ``PlanCancelled`` between stages. A corridor load or
a lower-bound computation already running finishes first.

Graph cache. Corridors are cut around endpoint *anchors* rounded to
``anchor_deg`` (default 0.01 degrees, about 1.1 km), so nearby queries
share one cached graph. Each corridor keeps every road within
``endpoint_radius_m`` (5 km or more) of its anchors, which covers the true
endpoints plus the snap radius (checked). The graph is still a corridor:
routes leaving it cannot be found.
"""

import logging
import math
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from .alternatives import AlternativesResult, Candidate, Preferences, generate_alternatives
from .corridor import DEFAULT_EXPANSION, CorridorSpec, GraphTooLargeError
from .costs import DetourBounds, Objective, ObjectiveWeights, ReferenceScales, objective
from .departure import DepartureOptions, DepartureResult, DepartureStats, DepartureWindow, optimise_departure
from .feasibility import FeasibilityPolicy
from .forecast import ExposureEvaluator
from .geo import haversine_m, validate_coordinate
from .graph import RoadGraph
from .memory import collector_paused
from .prediction import PredictionExposureEvaluator
from .schemas import Closure, Coordinate, VehicleProfile
from .search.context import SearchContext
from .search.time_dependent import DEFAULT_TIME_RESOLUTION_S, search_route
from .store import corridor_places
from .travel_time import FreeFlowTravelTime, TravelTimeProvider
from .traversal import find_feasible_path, snap_tiers

log = logging.getLogger("fogroute.routing")
MAX_WINDOW = timedelta(hours=24)
FORECAST_MARGIN = timedelta(hours=24)  # shortest period after the last departure whose forecast is loaded
FAR_SNAP_M = 1000.0                    # how far to look for a road that joins the other end, if the nearest ones do not
SLOWEST_TRIP_MPS = 10.0                # straight-line pace a longer trip is assumed to keep


def forecast_margin(origin: Coordinate, destination: Coordinate) -> timedelta:
    """Long enough for the drive, detours included, to end inside the loaded forecast."""
    return max(FORECAST_MARGIN, timedelta(seconds=haversine_m(origin, destination) / SLOWEST_TRIP_MPS))


def is_outdated(exposure: ExposureEvaluator) -> bool:
    """Whether any of the loaded forecast has been superseded by one that could not be
    loaded. It may be shown, marked as old, but nothing is chosen by it."""
    ask = getattr(exposure, "freshness", None)
    known = ask() if callable(ask) else None
    return bool(known and known["stale"])


class PlanCancelled(RuntimeError):
    """The caller cancelled the plan (e.g. its HTTP request timed out)."""


class _NoWay(Exception):
    """Known for certain from the first roads read: a wider corridor would not help."""

    def __init__(self, status: str, message: str, graph: RoadGraph):
        super().__init__(message)
        self.status, self.graph = status, graph


class _ProbeTruncated(RuntimeError):
    """The connectivity search ran out of time: no verdict, so do not widen."""


@dataclass(frozen=True)
class RouteRequest:
    origin: Coordinate
    destination: Coordinate
    departure: datetime                    # earliest departure (aware)
    latest_departure: datetime | None = None
    arrival_deadline: datetime | None = None
    weights: ObjectiveWeights = ObjectiveWeights(time=1.0, exposure=1.0)
    detour: DetourBounds = DetourBounds(max_extra_ratio=0.25)
    wait_weight: float = 1.0
    exposure_ref: float | None = None
    profile: VehicleProfile = VehicleProfile()
    closures: tuple[Closure, ...] = ()
    extra_alternatives: int = 2
    max_routes: int | None = None
    pareto: bool = False
    time_resolution_s: float = DEFAULT_TIME_RESOLUTION_S
    departure_step_s: float = 1800.0
    departure_refine_s: float = 300.0
    max_departure_searches: int = 6
    time_budget_s: float = 30.0
    max_snap_m: float = 250.0

    def __post_init__(self):
        validate_coordinate(self.origin)
        validate_coordinate(self.destination)
        for t in (self.departure, self.latest_departure, self.arrival_deadline):
            if t is not None and t.utcoffset() is None:
                raise ValueError("times must be timezone-aware")
        if self.latest_departure is not None:
            if self.latest_departure < self.departure:
                raise ValueError("latest_departure is before departure")
            if self.latest_departure - self.departure > MAX_WINDOW:
                raise ValueError("departure window longer than 24 h")
        if self.arrival_deadline is not None and self.arrival_deadline <= self.departure:
            raise ValueError("arrival_deadline must be after departure")
        if not (0 < self.time_budget_s <= 600):
            raise ValueError("time_budget_s must be in (0, 600]")
        if not (0 < self.max_snap_m <= 2000):
            raise ValueError("max_snap_m must be in (0, 2000]")
        if self.extra_alternatives < 0 or self.extra_alternatives > 5:
            raise ValueError("extra_alternatives must be 0..5")
        if self.max_routes is not None and self.max_routes < 1:
            raise ValueError("max_routes must be positive")
        if haversine_m(self.origin, self.destination) < 1.0:
            raise ValueError("origin and destination coincide")

    @property
    def window(self) -> DepartureWindow | None:
        if self.latest_departure is None or self.latest_departure == self.departure:
            return None
        return DepartureWindow(self.departure, self.latest_departure, self.arrival_deadline)


@dataclass(frozen=True)
class ScoredRoute:
    roles: tuple[str, ...]
    candidate: Candidate
    departure: datetime  # UTC
    wait_s: float
    objective: Objective  # J with the plan's scales, waiting priced


@dataclass(frozen=True)
class RoutePlan:
    status: str
    region: str | None = None
    graph: RoadGraph | None = None
    departure: datetime | None = None          # chosen departure, UTC
    departure_result: DepartureResult | None = None
    alternatives: AlternativesResult | None = None
    routes: tuple[ScoredRoute, ...] = ()       # chosen departure first, then leave-now comparison
    scales: ReferenceScales | None = None
    timings: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    graph_info: dict = field(default_factory=dict)


class GraphCache:
    """Thread-safe LRU of corridor graphs, loading each key once.

    Holds at most ``capacity`` graphs and, with ``max_edges``, at most that
    many edges in all: a few long corridors take as much memory as many short
    ones. The graph just loaded is always kept, whatever its size."""

    def __init__(self, capacity: int = 4, max_edges: int | None = None):
        self.capacity = capacity
        self.max_edges = max_edges
        self._graphs: OrderedDict = OrderedDict()
        self._lock = threading.Lock()
        self._loading: dict = {}
        self.hits = self.misses = 0

    def get(self, key, load: Callable[[], RoadGraph]) -> tuple[RoadGraph, bool]:
        with self._lock:
            if key in self._graphs:
                self._graphs.move_to_end(key)
                self.hits += 1
                return self._graphs[key], True
            gate = self._loading.setdefault(key, threading.Lock())
        with gate:
            with self._lock:
                if key in self._graphs:
                    self.hits += 1
                    return self._graphs[key], True
            graph = load()
            with self._lock:
                self.misses += 1
                self._graphs[key] = graph
                self._graphs.move_to_end(key)
                while len(self._graphs) > self.capacity or (
                        len(self._graphs) > 1 and self.max_edges is not None
                        and sum(_edge_count(g) for g in self._graphs.values()) > self.max_edges):
                    _, evicted = self._graphs.popitem(last=False)
                    if isinstance(evicted, RoadGraph):
                        evicted.forget()
                self._loading.pop(key, None)
            return graph, False

    def clear(self) -> None:
        with self._lock:
            self._graphs.clear()


def _edge_count(graph) -> int:
    try:
        return len(graph.edges)
    except TypeError:
        return 0


def _anchor(point: Coordinate, step: float) -> Coordinate:
    return Coordinate(round(round(point.lat / step) * step, 6), round(round(point.lon / step) * step, 6))


class RoutingEngine:
    def __init__(
        self,
        select_provider: Callable[[Coordinate, Coordinate], object],
        *,
        travel_time: Callable[[object], TravelTimeProvider] | None = None,
        specs=DEFAULT_EXPANSION,
        cache_size: int = 4,
        cache_edges: int | None = None,
        anchor_deg: float = 0.01,
    ):
        """``select_provider(origin, destination)`` returns a ``GraphProvider``
        (with ``region`` and ``path``/``meta`` when available), e.g.
        ``RegionRegistry.select``. ``travel_time(provider)`` builds the
        travel time model for that region (default: free flow)."""
        self.select_provider = select_provider
        self.travel_time = travel_time or (lambda provider: FreeFlowTravelTime())
        self.specs = tuple(specs)
        self.cache = GraphCache(cache_size, cache_edges)
        self.anchor_deg = anchor_deg

    @staticmethod
    def _joined_ends(graph, policy, request, start, ends, pieces):
        """Snaps of both ends on one network, moving as little as possible to a road
        somewhat farther away; ``None`` if there is none within ``FAR_SNAP_M``."""
        def near(place, on):
            return snap_tiers(graph, policy, place, max(FAR_SNAP_M, request.max_snap_m), start, on)

        origins, destinations = near(request.origin, pieces[1]), near(request.destination, pieces[0])
        if origins and (not destinations or origins[0][0].distance_m <= destinations[0][0].distance_m):
            return origins, ends[1]
        if destinations:
            return ends[0], destinations
        both = near(request.origin, {0}), near(request.destination, {0})  # 0: the main network
        return both if all(both) else None

    def _graph(self, provider, origin, destination, policy, at, max_snap_m, probe=None, on_load=None):
        """Corridor graph with a feasible connection, widening as needed.

        ``probe(graph)`` decides whether the graph connects the ends (default:
        breadth-first feasibility search); it returns (connected, extra).
        ``on_load()`` is called when roads have to be read from the store."""
        a, b = _anchor(origin, self.anchor_deg), _anchor(destination, self.anchor_deg)
        slack = max(haversine_m(origin, a), haversine_m(destination, b)) + max_snap_m
        identity = (getattr(provider, "path", id(provider)), (getattr(provider, "meta", None) or {}).get("built_at"))
        info: dict = {}
        graph = None
        for level, spec in enumerate(self.specs):
            if spec.endpoint_radius_m < slack:
                spec = replace(spec, endpoint_radius_m=slack)
            started = time.perf_counter()

            def load(spec=spec):
                if on_load is not None:
                    on_load()
                return provider.corridor(a, b, spec)

            try:
                graph, hit = self.cache.get((identity, a, b, spec), load)
            except GraphTooLargeError:
                if graph is None:
                    raise
                break
            info = {"edges": len(graph.edges), "nodes": len(graph.nodes), "expansion_level": level,
                    "cache_hit": hit, "load_s": round(time.perf_counter() - started, 3),
                    "corridor": graph.metadata.get("corridor")}
            if probe is None:
                ok = find_feasible_path(graph, policy, origin, destination, at=at,
                                        max_snap_m=max_snap_m).status == "ok"
                extra = None
            else:
                ok, extra = probe(graph)
            info["probe"] = extra
            if ok:
                return graph, info, True
        return graph, info, False

    @collector_paused()
    def plan(self, request: RouteRequest, exposure: ExposureEvaluator, *, cancel=None,
             travel_time: Callable[[TravelTimeProvider, ExposureEvaluator], TravelTimeProvider] | None = None,
             ) -> RoutePlan:
        """``cancel``: optional object with ``is_set()``; see the module notes.
        ``travel_time(base, exposure)`` replaces the region's travel times for
        this plan only."""
        began = time.perf_counter()
        deadline = began + request.time_budget_s
        timings: dict = {}
        warnings: set[str] = set()

        def check_cancel() -> None:
            if cancel is not None and cancel.is_set():
                raise PlanCancelled("plan cancelled")

        def left() -> float:
            return max(0.0, deadline - time.perf_counter())

        check_cancel()

        provider = self.select_provider(request.origin, request.destination)
        region = getattr(provider, "region", None)
        policy = FeasibilityPolicy(request.profile, request.closures)
        travel = self.travel_time(provider)
        if travel_time is not None:
            travel = travel_time(travel, exposure)
        start = request.departure.astimezone(timezone.utc)

        forecast_until = (request.latest_departure or start) + forecast_margin(request.origin, request.destination)
        halted = cancel.is_set if cancel is not None else lambda: False

        roads_read = threading.Event()

        def anticipate() -> None:
            if roads_read.is_set():
                return  # the roads were quicker than this thread: nothing left to guess
            try:
                exposure.anticipate(*corridor_places(request.origin, request.destination, self.specs[0], provider),
                                    start, forecast_until, stop=halted, timeout_s=left())
            except Exception:  # only a head start: ``prepare`` asks again and reports what goes wrong
                log.warning("early forecast download failed", exc_info=True)

        early: list[threading.Thread] = []

        def on_load() -> None:
            if not early and isinstance(exposure, PredictionExposureEvaluator):
                early.append(threading.Thread(target=anticipate, name="fogroute-forecast", daemon=True))
                early[0].start()

        def probe(graph):
            # The fastest-route search is the connectivity test: it is needed
            # anyway, it applies exactly the rules every later search applies,
            # and its lower bounds stay in the context for the other searches.
            check_cancel()
            roads_read.set()
            ends = [snap_tiers(graph, policy, place, request.max_snap_m, start)
                    for place in (request.origin, request.destination)]
            for status, name, tiers in zip(("origin_snap_failed", "destination_snap_failed"),
                                           ("origin", "destination"), ends):
                if not tiers:
                    raise _NoWay(status, f"no road this vehicle may use within {request.max_snap_m:.0f} m of the {name}",
                                 graph)
            here, there = ({graph.piece_of(s.edge_id) for tier in tiers for s in tier} for tiers in ends)
            if None not in here | there and not here & there:
                # Paths inside a palace ground or a campus are often a piece of their own.
                nearest, ends = ends, self._joined_ends(graph, policy, request, start, ends, (here, there))
                for name, old, new in zip(("start", "destination"), nearest, ends or ()):
                    if new is not old:
                        warnings.add(f"the roads nearest to the {name} do not join the road network; the route uses"
                                     f" one {new[0][0].distance_m:.0f} m away")
            if ends is None:
                raise _NoWay("no_road_connection", "no road joins these places: they are on separate parts of the"
                             " road network", graph)
            prepare = getattr(exposure, "prepare", None)
            if prepare is not None:
                loading = time.perf_counter()
                limits = {"stop": cancel.is_set if cancel is not None else None, "timeout_s": left()} \
                    if isinstance(exposure, PredictionExposureEvaluator) else {}
                prepare(graph, start, forecast_until, **limits)
                timings["forecast_s"] = round(timings.get("forecast_s", 0.0) + time.perf_counter() - loading, 3)
                check_cancel()
            context = SearchContext(graph, policy, travel, exposure, start, request.origin,
                                    request.destination, max_snap_m=request.max_snap_m,
                                    origin_tiers=ends[0], destination_tiers=ends[1])
            context.cancel = cancel
            fastest = search_route(context, ObjectiveWeights(time=1.0), ReferenceScales(1.0, 1.0, 1.0),
                                   time_resolution_s=request.time_resolution_s, timeout_s=max(1.0, left()))
            check_cancel()
            if fastest.path.status != "ok" and fastest.stats.truncated:
                # Out of time is not "no connection": widening would load a
                # larger corridor for nothing.
                raise _ProbeTruncated()
            return fastest.path.status == "ok", context

        t = time.perf_counter()
        try:
            graph, graph_info, connected = self._graph(provider, request.origin, request.destination, policy, start,
                                                       request.max_snap_m, probe, on_load)
        except _NoWay as reason:
            timings["graph_s"] = round(time.perf_counter() - t, 3)
            return RoutePlan(reason.status, region, reason.graph, timings=timings, warnings=(str(reason),))
        except _ProbeTruncated:
            timings["graph_s"] = round(time.perf_counter() - t, 3)
            return RoutePlan("timeout", region, None, timings=timings,
                             warnings=("time budget exhausted before any route was found",))
        context = graph_info.pop("probe", None)
        timings["graph_s"] = round(time.perf_counter() - t, 3)
        timings["first_route_s"] = round(time.perf_counter() - began, 3)
        check_cancel()
        if graph is None or not connected:
            return RoutePlan("no_route", region, graph, timings=timings, graph_info=graph_info,
                             warnings=("no feasible route in any corridor",))

        chosen, departure_result, scales = start, None, None
        window = request.window
        if window is not None and is_outdated(exposure):
            # Advice to wait for fog that a newer forecast may no longer have would be worse than none.
            departure_result = DepartureResult("outdated_forecast", None, None, (), (), None, None, DepartureStats())
            warnings.add("departure times are not compared: the forecast in hand is out of date")
        elif window is not None:
            options = DepartureOptions(
                weights=request.weights, detour=request.detour, exposure_ref=request.exposure_ref,
                wait_weight=request.wait_weight, coarse_step_s=request.departure_step_s,
                refine_step_s=min(request.departure_refine_s, request.departure_step_s),
                max_searches=request.max_departure_searches, time_resolution_s=request.time_resolution_s,
                search_timeout_s=max(1.0, 0.25 * left()), total_timeout_s=0.5 * left())
            departure_result = optimise_departure(context, window, options)
            check_cancel()
            timings["departure_s"] = departure_result.stats.seconds
            warnings.update(departure_result.warnings)
            if departure_result.status == "no_forecast":
                pass  # leave at the earliest time, with the fog reported as unknown
            elif departure_result.status != "ok":
                return RoutePlan(departure_result.status, region, graph, None, departure_result, timings=timings,
                                 warnings=tuple(sorted(warnings)), graph_info=graph_info)
            else:
                chosen, scales = departure_result.best.departure, departure_result.scales

        prefs = Preferences(
            weights=request.weights, detour=request.detour,
            exposure_ref=scales.exposure if scales else request.exposure_ref,
            time_resolution_s=request.time_resolution_s, extra_alternatives=request.extra_alternatives,
            max_routes=request.max_routes,
            pareto=request.pareto, pareto_resolution_s=request.time_resolution_s,
            search_timeout_s=max(1.0, left()),
            total_timeout_s=max(1.0, left()))
        chosen_context = context if chosen == start else context.for_departure(chosen)
        alternatives = generate_alternatives(chosen_context, prefs)
        check_cancel()
        timings["alternatives_s"] = alternatives.timings.get("total_s")
        timings["searches"] = {k: v for k, v in alternatives.timings.items() if k != "total_s"}
        warnings.update(alternatives.warnings)
        if alternatives.status != "ok":
            return RoutePlan(alternatives.status, region, graph, chosen, departure_result, alternatives,
                             timings=timings, warnings=tuple(sorted(warnings)), graph_info=graph_info)
        scales = scales or alternatives.scales
        wait = (chosen - start).total_seconds()

        def scored(roles, cand, depart, wait_s):
            metrics = replace(cand.metrics, wait_s=wait_s)
            return ScoredRoute(roles, replace(cand, evaluation=replace(cand.evaluation, metrics=metrics)),
                               depart, wait_s, objective(metrics, request.weights, scales,
                                                         wait_weight=request.wait_weight))

        routes = [scored(c.roles, c, chosen, wait) for c in alternatives.candidates]
        if departure_result is not None and wait > 0 and departure_result.leave_now is not None:
            now = departure_result.leave_now
            cand = Candidate(("leave_now",), now.path, now.evaluation, now.objective, now.approximate, 0.0)
            routes.append(scored(("leave_now",), cand, now.departure, 0.0))
        timings["total_s"] = round(time.perf_counter() - began, 3)
        return RoutePlan("ok", region, graph, chosen, departure_result, alternatives, tuple(routes), scales,
                         timings, tuple(sorted(warnings)), graph_info)
