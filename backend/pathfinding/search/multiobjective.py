"""Multi-objective time-dependent search over (drive time, distance, exposure).

Returns Pareto-optimal routes: none is beaten on all three objectives by
another feasible route within the bounds. Labels carry exact arrival times as
in ``time_dependent``; states are edges (turn restrictions need them).

Dominance between labels at one state (all objectives minimised):

``exact`` (``time_resolution_s=0``)
    Only labels arriving at the same instant are compared. Their futures are
    identical, so the one no worse in distance and exposure is kept.
``time-invariant`` (chosen automatically)
    When travel times, exposure and closures do not depend on the clock, an
    earlier arrival can copy any continuation of a later one, so labels are
    compared on (arrival, distance, exposure) across all times. Also exact.
``bucketed`` (``time_resolution_s > 0``, APPROXIMATE)
    (arrival, distance, exposure) dominance within each time bucket. A later
    arrival can meet less fog, so a dropped label may have led to a Pareto
    route; merges across different arrival times are counted.

Labels are also dropped when their optimistic vector (time and distance plus
admissible lower bounds from the shared ``SearchContext``, exposure + 0) is
weakly dominated by a route already found. Labels are expanded in
lexicographic order of that vector, with deterministic ties. Objectives are
compared with an absolute tolerance of 1e-6 (seconds, metres, exposure
units): timestamps are microsecond-rounded, so equal physical routes can
differ by that much, and such a difference is no reason to offer a slower
route. One route is kept per vector within that tolerance.

Delay loops are forbidden as in ``time_dependent``; traversals with unknown
exposure are not driven. ``max_duration_s`` (the detour horizon) is
required. Label caps, a route cap and a timeout bound the work; hitting any
of them is reported as truncation. Pareto optimality is only claimed within
the loaded graph, the snap candidates and these bounds.
"""

import heapq
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Sequence

from ..schemas import PathResult, Snap
from ..traversal import path_length_m
from .context import SearchContext
from .static import ENTERED, GOAL, START
from .time_dependent import CHECKPOINT, _is_twin, _Label, _loop_exits

TOLERANCE = 1e-6  # seconds, metres, exposure units: differences below this are noise


@dataclass(frozen=True)
class ParetoRoute:
    path: PathResult
    drive_s: float
    length_m: float
    exposure: float
    arrival: datetime  # UTC

    @property
    def vector(self) -> tuple[float, float, float]:
        return (self.drive_s, self.length_m, self.exposure)


@dataclass(frozen=True)
class ParetoStats:
    mode: str                  # exact | time-invariant | bucketed
    time_resolution_s: float
    expanded: int
    labels: int                # labels created
    max_labels_at_state: int   # most labels kept at one state at once
    dominated_local: int       # dropped by a label at the same state
    dominated_global: int      # dropped by a route already found
    approximate_merges: int    # local drops between different arrival times (bucketed only)
    pruned_horizon: int
    pruned_loops: int
    unknown_exposure_edges: int
    truncated: bool
    seconds: float
    tolerance: tuple = (TOLERANCE, TOLERANCE, TOLERANCE)

    @property
    def exact(self) -> bool:
        return (not self.truncated and all(x <= TOLERANCE for x in self.tolerance)
                and (self.mode != "bucketed" or not self.approximate_merges))


@dataclass(frozen=True)
class ParetoResult:
    status: str                       # ok | no_route | truncated | *_snap_failed
    routes: tuple[ParetoRoute, ...]   # sorted by drive time
    stats: ParetoStats
    warnings: tuple[str, ...]


class _ParetoLabel(_Label):
    __slots__ = ("d", "r", "alive")

    def __init__(self, t, d, r, parent, edge, kind, snap, node, depth, nodes):
        super().__init__(0.0, t, parent, edge, kind, snap, node, depth, nodes)
        self.d, self.r, self.alive = d, r, True


def _weakly(a: tuple, b: tuple, tol: tuple) -> bool:
    """``a`` is no worse than ``b`` in every objective, up to ``tol``."""
    return a[0] <= b[0] + tol[0] and a[1] <= b[1] + tol[1] and a[2] <= b[2] + tol[2]


class _ParetoSearch:
    def __init__(self, context, mode, resolution, max_duration_s, max_labels_per_state, max_labels,
                 max_routes, deadline, forbid_loops, tolerance):
        self.context, self.graph = context, context.graph
        self.mode, self.resolution = mode, resolution
        self.max_duration_s = max_duration_s
        self.max_labels_per_state, self.max_labels, self.max_routes = max_labels_per_state, max_labels, max_routes
        self.deadline, self.forbid_loops = deadline, forbid_loops
        self.tol = tolerance
        self.counters = dict(expanded=0, labels=0, max_labels_at_state=0, dominated_local=0,
                             dominated_global=0, approximate_merges=0, pruned_horizon=0,
                             pruned_loops=0, unknown_exposure_edges=0)
        self.truncated = False

    def time_key(self, t: float):
        if self.mode == "exact":
            return t
        if self.mode == "time-invariant":
            return 0
        return math.floor(t / self.resolution)

    def step(self, edge, t, a, b, seconds):
        """(seconds, metres, exposure) or None when exposure is unknown."""
        exposure = self.context.exposure_cost(edge, t, a, b, seconds)
        if exposure is None:
            self.counters["unknown_exposure_edges"] += 1
            return None
        return seconds, (b - a) * edge.length_m, exposure

    def run(self, origins: Sequence[Snap], destinations: Sequence[Snap]) -> list[_ParetoLabel]:
        graph, counters, context = self.graph, self.counters, self.context
        goals = {s.edge_id: s for s in destinations}
        seconds_left, metres_left = context.lower_bounds(destinations)
        kept: dict[tuple, list[_ParetoLabel]] = {}
        heap: list = []
        found: list[_ParetoLabel] = []
        seq = 0

        def beaten(vector) -> bool:
            for route in found:
                if _weakly((route.t, route.d, route.r), vector, self.tol):
                    return True
            return False

        def push(key, label: _ParetoLabel, optimistic: tuple) -> None:
            nonlocal seq
            if beaten(optimistic):
                counters["dominated_global"] += 1
                return
            mine = (label.t, label.d, label.r)
            bucket = kept.setdefault(key, [])
            for other in bucket:
                if _weakly((other.t, other.d, other.r), mine, self.tol):
                    counters["dominated_local"] += 1
                    if other.t != label.t and self.mode == "bucketed":
                        counters["approximate_merges"] += 1
                    return
            survivors = []
            for other in bucket:
                if _weakly(mine, (other.t, other.d, other.r), self.tol):
                    other.alive = False
                    counters["dominated_local"] += 1
                    if other.t != label.t and self.mode == "bucketed":
                        counters["approximate_merges"] += 1
                else:
                    survivors.append(other)
            if len(survivors) >= self.max_labels_per_state or counters["labels"] >= self.max_labels:
                self.truncated = True
                bucket[:] = survivors
                return
            survivors.append(label)
            bucket[:] = survivors
            counters["labels"] += 1
            counters["max_labels_at_state"] = max(counters["max_labels_at_state"], len(survivors))
            heapq.heappush(heap, (optimistic, seq, label))
            seq += 1

        for snap in origins:
            label = _ParetoLabel(0.0, 0.0, 0.0, None, snap.edge_id, START, snap, None, 0, {})
            push((snap.edge_id, START, self.time_key(0.0)), label, (0.0, 0.0, 0.0))

        while heap:
            if counters["expanded"] % 1024 == 0 and (time.perf_counter() > self.deadline or self.context.cancelled()):
                self.truncated = True
                break
            optimistic, _, label = heapq.heappop(heap)
            if not label.alive:
                continue
            if beaten(optimistic):
                counters["dominated_global"] += 1
                continue
            if label.kind == GOAL:
                found.append(label)
                if len(found) >= self.max_routes:
                    self.truncated = bool(heap)
                    break
                continue
            counters["expanded"] += 1
            edge = graph.edges[label.edge]
            begin = label.snap.fraction if label.kind == START else 0.0
            t, d, r = label.t, label.d, label.r

            goal = goals.get(label.edge)
            if goal is not None and goal.fraction >= begin:
                seconds = context.duration(edge, t, begin, goal.fraction)
                if t + seconds <= self.max_duration_s:  # horizon before exposure
                    s = self.step(edge, t, begin, goal.fraction, seconds)
                    if s is not None:
                        vec = (t + s[0], d + s[1], r + s[2])
                        push((label.edge, GOAL, 0),
                             _ParetoLabel(*vec, label, label.edge, GOAL, goal, None, label.depth + 1, None), vec)

            seconds = context.duration(edge, t, begin, 1.0)
            t_end = t + seconds
            node = edge.id.v
            remaining = seconds_left.get(node)
            if remaining is None or t_end + remaining > self.max_duration_s:
                counters["pruned_horizon"] += 1
                continue
            s = self.step(edge, t, begin, 1.0, seconds)
            if s is None:
                continue
            d_end, r_end = d + s[1], r + s[2]
            optimistic = (t_end + remaining, d_end + metres_left[node], r_end)
            t_key, depth = self.time_key(t_end), label.depth + 1
            blocked = _loop_exits(context, label, node) if self.forbid_loops else None
            for nxt in context.view.successors(edge, context.at(t_end) if context.view.timed else None):
                if self.forbid_loops and ((blocked is not None and nxt.id in blocked)
                                          or _is_twin(graph.edges[label.first.edge], nxt)):
                    counters["pruned_loops"] += 1
                    continue
                child = _ParetoLabel(t_end, d_end, r_end, label, nxt.id, ENTERED, None, node, depth, None)
                if depth % CHECKPOINT == 0:
                    child.nodes = child.path_nodes()
                push((nxt.id, ENTERED, t_key), child, optimistic)
        return found


def pareto_routes(
    context: SearchContext,
    *,
    max_duration_s: float,
    time_resolution_s: float = 0.0,
    max_labels_per_state: int = 64,
    max_labels: int = 2_000_000,
    max_routes: int = 50,
    timeout_s: float = 60.0,
    allow_loops: bool = False,
    tolerance: tuple[float, float, float] = (TOLERANCE, TOLERANCE, TOLERANCE),
) -> ParetoResult:
    """Pareto-optimal routes over (drive seconds, metres, exposure).

    ``tolerance`` (seconds, metres, exposure units) above the 1e-6 default
    gives an APPROXIMATE epsilon-Pareto set: labels within the tolerance of
    another are dropped at every state, so errors can add up along a route
    and coverage of the true frontier is not guaranteed. On real road graphs
    the exact frontier is full of near-copies of one route (a second for a
    few metres), so a coarse tolerance is what makes it usable.
    """
    if len(tolerance) != 3 or any(not (0 <= x < math.inf) for x in tolerance):
        raise ValueError("tolerance needs three finite, nonnegative values")
    tolerance = tuple(max(x, TOLERANCE) for x in tolerance)
    coarse = any(x > TOLERANCE for x in tolerance)
    if not (0 < max_duration_s < math.inf):
        raise ValueError("max_duration_s must be positive and finite")
    if not (time_resolution_s >= 0) or math.isinf(time_resolution_s):
        raise ValueError("time_resolution_s must be finite and >= 0")
    if context.travel_time_invariant and context.exposure_time_invariant and not context.timed_closures:
        mode, resolution = "time-invariant", math.inf
    elif time_resolution_s == 0:
        mode, resolution = "exact", 0.0
    else:
        mode, resolution = "bucketed", float(time_resolution_s)

    began = time.perf_counter()
    search = _ParetoSearch(context, mode, resolution, max_duration_s, max_labels_per_state, max_labels,
                           max_routes, began + timeout_s, not allow_loops, tolerance)

    def finish(status, routes=()):
        stats = ParetoStats(mode, resolution, **search.counters, truncated=search.truncated,
                            seconds=time.perf_counter() - began, tolerance=tolerance)
        warnings = set(context.graph.metadata.get("warnings", ()))
        if mode == "bucketed":
            warnings.add(f"approximate: time-bucketed Pareto search ({resolution:g} s buckets,"
                         f" {search.counters['approximate_merges']} merges); routes may be missing")
        if coarse:
            warnings.add(f"approximate: epsilon-Pareto set (tolerance {tolerance[0]:g} s,"
                         f" {tolerance[1]:g} m, {tolerance[2]:g} exposure); routes may be missing")
        if search.truncated:
            warnings.add("Pareto search truncated by label, route or time limits; routes may be missing")
        return ParetoResult(status, tuple(routes), stats, tuple(sorted(warnings)))

    if not context.origin_tiers:
        return finish("origin_snap_failed")
    if not context.destination_tiers:
        return finish("destination_snap_failed")
    pairs = sorted(
        (o[0].distance_m + d[0].distance_m, i, j)
        for i, o in enumerate(context.origin_tiers)
        for j, d in enumerate(context.destination_tiers)
    )
    for _, i, j in pairs:
        if context.trapped(i, j):
            continue
        labels = search.run(context.origin_tiers[i], context.destination_tiers[j])
        if labels:
            routes = []
            for label in labels:
                edges, origin = label.edges(), label.origin()
                path = PathResult("ok", tuple(edges), origin, label.snap,
                                  path_length_m(context.graph, edges, origin, label.snap))
                routes.append(ParetoRoute(path, label.t, label.d, label.r,
                                          context.start + timedelta(seconds=label.t)))
            routes.sort(key=lambda r: r.vector)
            return finish("ok", routes)
        if search.truncated:
            break
    return finish("truncated" if search.truncated else "no_route")
