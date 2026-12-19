"""Per-query state shared by every search for one origin, destination and departure.

Building feasibility caches, reverse adjacency and lower bounds costs about as
much as a search on a corridor graph, and route alternatives run several
searches over the same graph. A ``SearchContext`` does that work once:

- snap candidates for the origin and destination (at the departure time);
- ``TimedFeasibility``: cached feasibility, timed closures checked on entry;
- reverse adjacency, then per destination tier two reverse Dijkstra searches
  giving lower bounds on remaining drive seconds and metres. Any nonnegative
  weighted sum of the two is a valid lower bound for that objective;
- a cache of exposure costs keyed by (edge, start, end fraction, exact entry
  time), so searches sharing a route prefix do not re-evaluate it;
- snap tier pairs proven unreachable (searched to exhaustion with no horizon,
  label-cap or unknown-exposure pruning, or an origin road trapped in a small
  component, ``trapped``), so later searches skip them;
- per-edge free-flow speeds, so durations skip re-parsing OSM tags;
- for penalised searches, a lower bound that includes the penalties
  (``weighted_bound``); and ``for_departure`` clones sharing all of the
  above across departure times. Bounds that know a loaded forecast are
  built per search, in ``forecast_bound``.

Everything here is pure memoisation: results are identical with or without it.
"""

import copy
import heapq
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Sequence

from ..feasibility import FeasibilityPolicy
from ..forecast import ExposureEstimate, ExposureEvaluator
from ..graph import RoadGraph
from ..schemas import Coordinate, RoadEdge, Snap
from ..travel_time import FreeFlowTravelTime, TravelTimeProvider, seconds_between
from ..traversal import snap_tiers
from .static import FeasibleView

BOUND_SAFETY = 1 - 1e-9  # keeps rounding from lifting a bound above the true value


class TimedFeasibility:
    """``FeasibleView`` with timed closures checked at the moment of entry.

    Everything except timed closures is cached once; nodes touched by a timed
    closure (directly or through an outgoing edge) fall back to the policy.
    """

    def __init__(self, graph: RoadGraph, policy: FeasibilityPolicy):
        self.graph, self.policy = graph, policy
        timed = [c for c in policy.closures if c.start is not None or c.end is not None]
        untimed_policy = copy.copy(policy)
        untimed_policy.closures = tuple(c for c in policy.closures if c not in timed)
        self.static = FeasibleView(graph, untimed_policy)
        self.timed = bool(timed)
        self.sensitive: set[int] = set()
        if timed:
            for closure in timed:
                self.sensitive.update(closure.node_ids)
            for edge in graph.edges.values():
                if any(edge.id in c.edge_ids or c.way_ids.intersection(edge.way_ids) for c in timed):
                    self.sensitive.add(edge.id.u)

    def successors(self, incoming: RoadEdge, at: datetime) -> list[RoadEdge]:
        node = incoming.id.v
        if node not in self.sensitive:
            return self.static.successors(incoming)
        return [
            o for o in self.graph.out_edges(node)
            if self.policy.check_edge(o, at).allowed
            and self.policy.check_transition(self.graph, incoming, o, at).allowed
        ]


@dataclass
class ContextStats:
    bound_searches: int = 0     # reverse Dijkstra runs (two per destination tier)
    bound_seconds: float = 0.0
    weighted_bound_searches: int = 0  # penalty-aware bounds (one per penalised search and tier pair)
    exposure_calls: int = 0     # evaluator calls actually made
    exposure_hits: int = 0      # served from the cache
    notes: list = field(default_factory=list)


class SearchContext:
    # Cooperative cancellation: an object with ``is_set()`` (e.g. threading.Event),
    # shared by every context derived with ``for_departure``. Searches stop at
    # their next deadline check once it is set, reporting truncation.
    cancel = None

    def cancelled(self) -> bool:
        return self.cancel is not None and self.cancel.is_set()

    def __init__(
        self,
        graph: RoadGraph,
        policy: FeasibilityPolicy,
        travel_time: TravelTimeProvider,
        exposure: ExposureEvaluator,
        departure: datetime,
        origin: Coordinate,
        destination: Coordinate,
        *,
        max_snap_m: float = 250.0,
        origin_tiers: Sequence[Sequence[Snap]] | None = None,
        destination_tiers: Sequence[Sequence[Snap]] | None = None,
        exposure_cache_limit: int = 1_000_000,
    ):
        if departure.utcoffset() is None:
            raise ValueError("departure must be timezone-aware")
        self.graph, self.policy = graph, policy
        self.travel_time, self.exposure = travel_time, exposure
        self.start = departure.astimezone(timezone.utc)
        self.origin, self.destination = origin, destination
        self._max_snap_m = max_snap_m
        self.origin_tiers = list(origin_tiers if origin_tiers is not None
                                 else snap_tiers(graph, policy, origin, max_snap_m, self.start))
        self.destination_tiers = list(destination_tiers if destination_tiers is not None
                                      else snap_tiers(graph, policy, destination, max_snap_m, self.start))
        self.timed_closures = any(c.start is not None or c.end is not None for c in policy.closures)
        self.stats = ContextStats()
        self._view: TimedFeasibility | None = None
        self._reverse: dict[int, list] | None = None
        self._bounds: dict[tuple, tuple[dict, dict]] = {}
        self.forecast_windows: dict = {}  # see forecast_bound; holds for this departure only
        self.known_paths: dict = {}  # edges -> route some search returned, at any departure
        self._exposure: dict[tuple, float | None] = {}
        self._exposure_limit = exposure_cache_limit
        self.dead_pairs: set[tuple[int, int]] = set()  # snap tier pairs proven unreachable
        self._trapped: dict = {}  # (origin tier, destination tier) -> proven unreachable
        # Per-edge speeds (m/s), when durations are FreeFlowTravelTime's own (not overridden).
        self._speeds: dict | None = ({} if isinstance(travel_time, FreeFlowTravelTime)
                                     and type(travel_time).traversal_seconds is FreeFlowTravelTime.traversal_seconds
                                     and type(travel_time).speed_kph is FreeFlowTravelTime.speed_kph else None)

    def for_departure(self, departure: datetime) -> "SearchContext":
        """A context for the same journey leaving at ``departure``.

        Shares what does not depend on the departure: the feasibility view,
        reverse adjacency and lower bounds (the bounds use time-invariant
        durations or the provider's speed ceiling, never the clock), and
        snap tiers and unreachable pairs when no closure is timed. The
        exposure cache is keyed by time since departure, so it starts empty.
        """
        if departure.utcoffset() is None:
            raise ValueError("departure must be timezone-aware")
        self.view  # build once, then share
        self._reverse_adjacency()
        other = copy.copy(self)  # shallow: the caches below stay shared objects
        other.start = departure.astimezone(timezone.utc)
        other.stats = ContextStats()
        other._exposure, other.forecast_windows = {}, {}
        if self.timed_closures:
            other._trapped = {}  # tiers are re-snapped below
            other.origin_tiers = snap_tiers(self.graph, self.policy, self.origin, self._max_snap_m, other.start)
            other.destination_tiers = snap_tiers(self.graph, self.policy, self.destination, self._max_snap_m,
                                                 other.start)
            other.dead_pairs = set()
        return other

    TRAP_CAP = 5_000  # states a trap check may visit before giving up (no verdict)

    def trapped(self, i: int, j: int) -> bool:
        """True if no route can lead from origin tier ``i`` to destination tier ``j``.

        Breadth-first over edge states with static feasibility, timed
        closures treated as open and no loop rule: a superset of what any
        search may drive. Only an exhausted exploration that met no goal edge
        proves the pair dead; past ``TRAP_CAP`` states it answers False.
        Lets searches skip snap candidates on a road trapped in a small
        component (common with one-way service roads) before paying for
        lower bounds.
        """
        key = (i, j)
        if key in self._trapped:
            return self._trapped[key]
        goals = {s.edge_id for s in self.destination_tiers[j]}
        starts = {s.edge_id for s in self.origin_tiers[i]}
        verdict = False
        if not starts & goals:
            static = self.view.static
            seen, frontier = set(starts), list(starts)
            while frontier and len(seen) <= self.TRAP_CAP:
                edge = self.graph.edges[frontier.pop()]
                for nxt in static.successors(edge):
                    if nxt.id in goals:
                        frontier = None
                        break
                    if nxt.id not in seen:
                        seen.add(nxt.id)
                        frontier.append(nxt.id)
                if frontier is None:
                    break
            verdict = frontier is not None and not frontier
        self._trapped[key] = verdict
        return verdict

    def drive_lower_bounds(self) -> tuple[float, float]:
        """``(seconds, metres)`` no feasible route from origin to destination can beat.

        Minimum over every snap candidate pair, from the relaxed reverse
        searches; ``(inf, inf)`` when no pair is even weakly connected.
        """
        best_s = best_m = math.inf
        origins = [s for tier in self.origin_tiers for s in tier]
        for tier in self.destination_tiers:
            seconds, metres = self.lower_bounds(tier)
            goals = {s.edge_id: s for s in tier}
            for o in origins:
                edge = self.graph.edges[o.edge_id]
                full_s, full_m = self._fastest_seconds(edge), edge.length_m
                goal = goals.get(o.edge_id)
                if goal is not None and goal.fraction >= o.fraction:
                    share = goal.fraction - o.fraction
                    best_s, best_m = min(best_s, share * full_s), min(best_m, share * full_m)
                node = edge.id.v
                if node in seconds:
                    rest = 1.0 - o.fraction
                    best_s = min(best_s, rest * full_s + seconds[node])
                    best_m = min(best_m, rest * full_m + metres[node])
        return best_s * BOUND_SAFETY, best_m * BOUND_SAFETY

    @property
    def view(self) -> TimedFeasibility:
        if self._view is None:
            self._view = TimedFeasibility(self.graph, self.policy)
        return self._view

    @property
    def travel_time_invariant(self) -> bool:
        return bool(getattr(self.travel_time, "time_invariant", False))

    @property
    def exposure_time_invariant(self) -> bool:
        return bool(getattr(self.exposure, "time_invariant", False))

    @property
    def travel_time_fifo(self) -> bool:
        """Entering any road later never means leaving it earlier."""
        return self.travel_time_invariant or bool(getattr(self.travel_time, "fifo", False))

    @property
    def exposure_floor(self) -> float:
        """Least exposure per second of driving on any road with a known forecast."""
        return max(0.0, float(getattr(self.exposure, "exposure_floor", 0.0) or 0.0))

    def remember(self, path) -> None:
        """Keep a found route as one that later searches have to beat."""
        if len(self.known_paths) < 16:
            self.known_paths.setdefault(path.edges, path)

    def at(self, seconds: float) -> datetime:
        return self.start + timedelta(seconds=seconds)

    # --- traversal ---

    def duration(self, edge: RoadEdge, t: float, a: float, b: float) -> float:
        """Seconds to drive ``edge`` from ``a`` to ``b`` entering ``t`` s after departure.

        Same arithmetic as ``evaluate_route``, so replays match exactly.
        """
        speeds = self._speeds
        if speeds is not None:
            # Free flow: FreeFlowTravelTime.traversal_seconds with the speed looked
            # up once per edge (same expression, so the same float).
            v = speeds.get(edge.id)
            if v is None:
                v = speeds[edge.id] = self.travel_time.speed_kph(edge)[0] / 3.6
            seconds = (b - a) * edge.length_m / v
        else:
            seconds = seconds_between(self.travel_time, edge, self.at(t), a, b)
        if not math.isfinite(seconds) or seconds < 0 or (seconds == 0 and b > a):
            raise ValueError(f"edge {edge.id}: invalid traversal time {seconds}")
        return seconds

    def exposure_cost(self, edge: RoadEdge, t: float, a: float, b: float, seconds: float) -> float | None:
        """Exposure for this traversal, or ``None`` when the evaluator says unknown."""
        key = (edge.id, a, b, t)
        try:
            cost = self._exposure[key]
            self.stats.exposure_hits += 1
            return cost
        except KeyError:
            pass
        self.stats.exposure_calls += 1
        estimate: ExposureEstimate = self.exposure.evaluate(edge, self.at(t), self.at(t + seconds), a, b)
        cost = estimate.cost if estimate.status == "ok" else None
        if len(self._exposure) < self._exposure_limit:
            self._exposure[key] = cost
        return cost

    # --- lower bounds ---

    def _fastest_seconds(self, edge: RoadEdge) -> float:
        if self.travel_time_invariant:
            return self.travel_time.traversal_seconds(edge, self.start, 1.0)
        fastest = getattr(self.travel_time, "min_seconds", None)
        if fastest is not None:  # a per-edge bound is far tighter than the global ceiling
            return fastest(edge)
        return edge.length_m / self.travel_time.max_speed_mps

    def _reverse_adjacency(self) -> dict:
        if self._reverse is None:
            self._reverse = {}
            for edge in self.graph.edges.values():
                self._reverse.setdefault(edge.id.v, []).append(
                    (edge.id.u, self._fastest_seconds(edge), edge.length_m, edge.id))
        return self._reverse

    def weighted_bound(self, destinations: Sequence[Snap], w_time: float, w_dist: float,
                       factors, seconds_left: dict | None = None, horizon_s: float = math.inf) -> dict:
        """Per node, a lower bound on the remaining cost of a search whose
        edge costs are multiplied by ``factors`` (each >= 1; missing: 1).

        Reverse Dijkstra, constraints relaxed as in ``lower_bounds``, with
        edge weight ``factor * (w_time * fastest seconds + w_dist * metres)``
        (exposure counted as zero). Tighter than the unpenalised bound, which
        ignores the factors; not cached (factors differ per search).

        With ``seconds_left`` (the plain time bound) and ``horizon_s``, nodes
        whose time bound exceeds the horizon are left out: no route within
        the horizon passes them, so every route the search may still drive
        stays inside, and the restricted bound remains admissible.
        """
        started = time.perf_counter()
        reverse = self._reverse_adjacency()
        restrict = seconds_left is not None and math.isfinite(horizon_s)
        dist: dict[int, float] = {}
        heap = []
        for snap in destinations:
            edge = self.graph.edges[snap.edge_id]
            weight = w_time * self._fastest_seconds(edge) + w_dist * edge.length_m
            heap.append((snap.fraction * weight * factors.get(edge.id, 1.0), edge.id.u))
        heapq.heapify(heap)
        while heap:
            d, node = heapq.heappop(heap)
            if node in dist:
                continue
            dist[node] = d
            for u, secs, metres, eid in reverse.get(node, ()):
                if u in dist:
                    continue
                if restrict:
                    left = seconds_left.get(u)
                    if left is None or left > horizon_s:
                        continue
                factor = factors.get(eid)
                weight = w_time * secs + w_dist * metres
                heapq.heappush(heap, (d + (weight if factor is None else weight * factor), u))
        self.stats.weighted_bound_searches += 1
        self.stats.bound_seconds += time.perf_counter() - started
        return {n: d * BOUND_SAFETY for n, d in dist.items()}

    def lower_bounds(self, destinations: Sequence[Snap]) -> tuple[dict, dict]:
        """``(seconds, metres)``: per node, lower bounds on what is left to drive.

        Reverse Dijkstra over every loaded edge with every constraint relaxed
        (feasibility, turns, loops), at the fastest any edge can be driven.
        Unreachable nodes are absent. Computed once per destination tier.
        """
        key = tuple((s.edge_id, s.fraction) for s in destinations)
        cached = self._bounds.get(key)
        if cached is not None:
            return cached
        started = time.perf_counter()
        self._reverse_adjacency()

        def dijkstra(index: int) -> dict:
            dist: dict[int, float] = {}
            heap = []
            for snap in destinations:
                edge = self.graph.edges[snap.edge_id]
                full = (self._fastest_seconds(edge), edge.length_m)[index]
                heap.append((snap.fraction * full, edge.id.u))
            heapq.heapify(heap)
            while heap:
                d, node = heapq.heappop(heap)
                if node in dist:
                    continue
                dist[node] = d
                for entry in self._reverse.get(node, ()):
                    if entry[0] not in dist:
                        heapq.heappush(heap, (d + entry[1 + index], entry[0]))
            self.stats.bound_searches += 1
            return {n: d * BOUND_SAFETY for n, d in dist.items()}

        result = (dijkstra(0), dijkstra(1))
        self._bounds[key] = result
        self.stats.bound_seconds += time.perf_counter() - started
        return result
