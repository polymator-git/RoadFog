"""Time-dependent route search: every label carries an exact arrival time.

What an edge costs depends on when it is entered: fog exposure, time-dependent
speeds and timed closures. So a cheaper label at a road state does not make a
dearer one there redundant. The dearer one may arrive later, after a fog
patch ahead has cleared. Vehicles never wait on the road; departure-time
choice is a separate step (P6).

Labels are ``(state, arrival time, cost)``, where a state is an edge as in
``static`` (needed for turn restrictions). They are generated lazily, in
order of cost plus an admissible lower bound (A*), with deterministic ties.
The bound comes from reverse Dijkstra searches over the loaded graph with
every constraint relaxed: remaining drive time (also used to enforce the
horizon early) and the time and distance terms of J; exposure counts as zero.
With a loaded forecast, ``forecast_bound`` replaces it by a much tighter one.
Arrival timestamps are never rounded; ``evaluate_route`` replays a result to
the same times and cost.

Labels at one state are merged according to ``time_resolution_s``:

``0``        exact: only labels arriving at the same instant merge, keeping
             the cheaper one. Optimal within the bounds below; can be slow.
``d > 0``    bucketed (APPROXIMATE; default 60 s): one label per state per ``d``-second
             window of arrival time, the cheapest. Two arrivals a few seconds
             apart can face different fog, so this can miss the optimum; the
             result reports how many such merges happened.
``inf``      node-only: one label per state. Wrong when costs depend on time;
             kept as a comparison baseline.

When nothing depends on the clock (no exposure weight, time-invariant speeds,
no timed closures) every arrival at a state has the same future, so one label
per state is exact and the search reduces to static A*. Under a horizon this
also needs the cheapest label to be the earliest, i.e. no distance weight.
The same holds for the fastest route alone when speeds depend on the clock but
are FIFO (``TravelTimeProvider.fifo``): arriving earlier is never worse.

Delay loops are forbidden by default. A route may pass a node again only to
leave it in a direction that was not permitted at its previous pass (a turn
restriction, one-way or the U-turn rule forced it round), and never turns
back over its origin road. So it can turn round where it must, but cannot
drive round a block or out and back to wait for fog to clear; waiting belongs
at the origin (departure-time choice). Because of this history rule, merging
two labels that arrive at the same instant can in principle drop one whose
history would have allowed a better continuation; the oracle tests check this.

Bounds: ``max_duration_s`` (horizon from departure, e.g. a detour cap over
the fastest route), ``max_labels_per_state`` and ``max_labels``, and a wall
clock ``timeout_s``. Hitting a label cap or the timeout is reported as
truncation. Optimality is only claimed within the loaded graph, the snap
candidates and these bounds.
"""

import heapq
import math
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Literal, Mapping, Sequence

from ..costs import ObjectiveWeights, ReferenceScales
from ..feasibility import FeasibilityPolicy
from ..forecast import ExposureEvaluator
from ..graph import RoadGraph
from ..schemas import Coordinate, EdgeId, PathResult, RoadEdge, Snap
from ..travel_time import EPOCH, TravelTimeProvider
from ..traversal import path_length_m
from . import forecast_bound
from .hops import Hops
from .context import SearchContext, TimedFeasibility  # noqa: F401  (re-exported)
from .static import ENTERED, GOAL, START

DEFAULT_TIME_RESOLUTION_S = 60.0
# A search allowed a tolerance also ends once its route is proven to be this close to the best
# and this many roads were looked at: by share, or by cost, in which 1 is the baseline's time or
# exposure (twice next to no fog is next to no fog). Only trips of many hours through fog get that far.
SETTLE_GAP, SETTLE_COST, SETTLE_AFTER = 0.03, 0.01, 150_000
TREE_REPAIRS = 3     # see ``tree_route``
TREE_DETOUR = 1e3    # cost factor on a road that made a tree's route infeasible

UnknownExposurePolicy = Literal["avoid", "penalize"]


@dataclass(frozen=True)
class TimeDependentStats:
    mode: str                 # exact | bucketed | node-only | time-invariant | fifo
    time_resolution_s: float
    expanded: int             # labels taken from the queue and expanded
    pushed: int
    labels: int               # distinct (state, time key) labels created
    max_labels_at_state: int
    approximate_merges: int   # labels dropped for another with a different arrival time
    pruned_horizon: int       # past the horizon, or cannot reach the destination
    pruned_loops: int         # extensions that would drive an optional loop
    unknown_exposure_edges: int  # traversals whose exposure was unknown
    truncated: bool           # a label cap or the timeout cut the search short
    seconds: float            # search only; excludes graph loading and snapping
    tolerance: float = 0.0    # the cost may exceed the best by this share
    gap: float | None = None  # proven with a loaded forecast: the best route costs at most this share less

    @property
    def exact(self) -> bool:
        """No approximation or truncation affected this search."""
        return not self.truncated and not self.tolerance and (self.mode in ("exact", "time-invariant", "fifo") or not self.approximate_merges)


@dataclass(frozen=True)
class TimeDependentRoute:
    path: PathResult
    cost: float | None        # J(P), the normalised objective; None without a route
    departure: datetime       # UTC
    arrival: datetime | None  # UTC
    stats: TimeDependentStats


def _is_twin(edge: RoadEdge, other: RoadEdge) -> bool:
    """The same road driven the other way (not a parallel road)."""
    return other.id.u == edge.id.v and other.id.v == edge.id.u and other.way_ids == edge.way_ids


def _loop_exits(context: SearchContext, label: "_Label", node: int) -> set | None:
    """Exits from ``node`` this route may not take because it could already
    have taken them when it last passed ``node`` (``None``: first pass).

    A route may come back to a node only to leave it in a way that was not
    permitted before (turn restriction, one-way, U-turn rule): turning round,
    never waiting.
    """
    previous = label.previous_pass(node)
    if previous is None:
        return None
    incoming = context.graph.edges[previous.skipped[-1] if previous.skipped else previous.parent.edge]
    return {o.id for o in context.view.successors(incoming, context.at(previous.t))}


CHECKPOINT = 32  # labels store their passed nodes every this many edges
# Labels pushed by one search, a memory ceiling. A pushed label stays in the
# heap until popped, and each CHECKPOINT-th one copies its route's nodes, so
# memory grows with pushes times route length: on a 1,900 km trip in fog the
# balanced search pushed about 110,000 labels a second at about 1.3 KB each and
# filled 2 GB in seconds. Normal searches on trips up to 1,000 km pushed at most
# 385,000 (about 0.8 KB each). Reaching the ceiling truncates the search like
# ``max_labels`` does: the best route found so far, flagged as possibly not optimal.
MAX_PUSHED = int(os.environ.get("FOGROUTE_MAX_SEARCH_PUSHES", "500000"))


class _Label:
    """One partial route: immutable once pushed, so its history never changes."""

    __slots__ = ("g", "t", "parent", "edge", "kind", "snap", "node", "depth", "nodes", "first", "skipped")

    def __init__(self, g, t, parent, edge, kind, snap, node, depth, nodes, skipped=()):
        self.g, self.t, self.parent = g, t, parent  # cost, seconds since departure
        self.edge, self.kind, self.snap = edge, kind, snap
        self.node = node      # node passed to enter ``edge`` (None for START and GOAL)
        self.depth = depth
        self.nodes = nodes    # {node: label that passed it}, at checkpoints only
        self.skipped = skipped  # roads driven between the parent's and this one, see ``hops``
        self.first = self if parent is None else parent.first  # the START label

    def previous_pass(self, node: int) -> "_Label | None":
        """The most recent label on this route that left ``node``, if any."""
        label = self
        while label is not None:
            if label.node == node:
                return label
            if label.nodes is not None:
                return label.nodes.get(node)
            label = label.parent
        return None

    def path_nodes(self) -> dict:
        collected, label = [], self
        while label.nodes is None:
            if label.node is not None:
                collected.append(label)
            label = label.parent
        out = dict(label.nodes)
        for passed in reversed(collected):
            out[passed.node] = passed
        return out

    def edges(self) -> list[EdgeId]:
        out, label = [], self
        while label is not None:
            if label.kind != GOAL:
                out.append(label.edge)
            out.extend(reversed(label.skipped))
            label = label.parent
        out.reverse()
        return out

    def origin(self) -> Snap:
        return self.first.snap

    def hopped(self) -> bool:
        label = self
        while label is not None and not label.skipped:
            label = label.parent
        return label is not None


class _Known:
    """A route found earlier, with the part of ``_Label`` a result needs."""

    def __init__(self, path: PathResult, g: float, t: float):
        self.path, self.g, self.t, self.snap = path, g, t, path.destination

    def edges(self) -> list[EdgeId]:
        return list(self.path.edges)

    def origin(self) -> Snap:
        return self.path.origin


class _Search:
    def __init__(self, context: SearchContext, weights, scales, resolution, max_duration_s,
                 max_labels_per_state, max_labels, deadline, unknown_exposure,
                 unknown_penalty_per_s, forbid_loops, edge_factors, tolerance, cost_cap=math.inf):
        self.context, self.graph = context, context.graph
        self.view = context.view
        self.w_time = weights.time / scales.time_s
        self.w_dist = weights.distance / scales.distance_m
        self.w_exp = weights.exposure / scales.exposure
        # Cost of a remaining second in the lower bound: its time, plus the
        # least exposure it can bring (zero unless the evaluator states a floor).
        floor = context.exposure_floor
        if unknown_exposure == "penalize":
            floor = min(floor, unknown_penalty_per_s)
        self.w_left = self.w_time + self.w_exp * floor
        self.resolution = resolution
        self.max_duration_s = max_duration_s
        self.max_labels_per_state, self.max_labels, self.deadline = max_labels_per_state, max_labels, deadline
        self.settled = False
        self.unknown_exposure, self.unknown_penalty_per_s = unknown_exposure, unknown_penalty_per_s
        self.edge_factors = edge_factors or {}
        self.max_pushed = MAX_PUSHED
        self.counters = dict(expanded=0, pushed=0, labels=0, max_labels_at_state=0,
                             approximate_merges=0, pruned_horizon=0, pruned_loops=0,
                             unknown_exposure_edges=0)
        self.truncated = False
        self.forbid_loops = forbid_loops
        self.tolerance, self.tolerated = tolerance, False
        self.cost_cap, self.capped = cost_cap, False
        self.banned: set[EdgeId] = set()  # roads that broke a route of the bound, see ``drivable``
        self.least = 0.0  # no route between the snaps searched last costs less

    def time_key(self, t: float):
        if self.resolution == 0:
            return t
        if math.isinf(self.resolution):
            return 0
        return math.floor(t / self.resolution)

    def traverse(self, edge: RoadEdge, t: float, a: float, b: float):
        """(cost, seconds) for driving ``edge`` from ``a`` to ``b`` entering at ``t``,
        or ``None`` if its exposure is unknown and unknown edges are avoided."""
        duration = self.context.duration(edge, t, a, b)
        cost = self.cost(edge, t, a, b, duration)
        return None if cost is None else (cost, duration)

    def cost(self, edge: RoadEdge, t: float, a: float, b: float, duration: float):
        """Objective cost of a traversal lasting ``duration``, or ``None`` (avoided unknown)."""
        cost = self.w_time * duration + self.w_dist * (b - a) * edge.length_m
        if self.w_exp:
            exposure = self.context.exposure_cost(edge, t, a, b, duration)
            if exposure is not None:
                cost += self.w_exp * exposure
            else:
                self.counters["unknown_exposure_edges"] += 1
                if self.unknown_exposure == "avoid":
                    return None
                cost += self.w_exp * self.unknown_penalty_per_s * duration
        factor = self.edge_factors.get(edge.id)
        if factor is not None:
            cost *= factor
        return cost

    def best_known(self, origins: Sequence[Snap], destinations: Sequence[Snap]) -> "_Known | None":
        """The cheapest route earlier searches found between these snaps, priced
        for this search: a cost to beat, and the answer if nothing beats it."""
        counters, best = dict(self.counters), None
        for path in self.context.known_paths.values():
            if path.origin not in origins or path.destination not in destinations:
                continue
            found = self.priced(path)
            if found is not None and (best is None or found.g < best.g):
                best = found
        self.counters.update(counters)
        return best

    def priced(self, path: PathResult) -> "_Known | None":
        """``path`` with its exact cost for this search; ``None`` if it is too
        slow or crosses an unknown stretch that must be avoided."""
        g, t, last = 0.0, 0.0, len(path.edges) - 1
        for k, eid in enumerate(path.edges):
            a = path.origin.fraction if k == 0 else 0.0
            b = path.destination.fraction if k == last else 1.0
            step = self.traverse(self.graph.edges[eid], t, a, b)
            if step is None:
                return None
            g, t = g + step[0], t + step[1]
            if t > self.max_duration_s:
                return None
        return _Known(path, g, t)

    def drivable(self, path: PathResult) -> bool:
        """Whether the search itself could drive ``path`` (no timed closures).
        Otherwise the first road it may not turn into joins ``banned``."""
        edges = [self.graph.edges[eid] for eid in path.edges]
        passed: set[int] = set()
        for before, after in zip(edges, edges[1:]):
            if after.id not in {o.id for o in self.view.successors(before, None)} or (
                    self.forbid_loops and (after.id.u in passed or _is_twin(edges[0], after))):
                self.banned.add(after.id)
                return False
            passed.add(after.id.u)
        return True

    def look_ahead(self, origins: Sequence[Snap], destinations: Sequence[Snap]):
        """``(bound, routes)``: the forecast-aware bound and the routes to beat,
        each with its exact cost. Routes earlier searches found count unless
        this search is penalised: then a different route is wanted."""
        context, timed = self.context, self.view.timed
        started = time.perf_counter()
        # Closures may have changed since a known route was found, so not with timed ones.
        known = None if timed else self.best_known(origins, destinations)
        offered: list[_Known] = []

        def price(route) -> float:
            """Exact cost of a route of the bound, kept if this search could have found it."""
            edges, start, end = route
            path = PathResult("ok", edges, start, end)
            found = self.priced(path) if self.drivable(path) else None
            if found is None:
                return math.inf
            offered.append(found)
            return found.g

        key = None if self.edge_factors or timed else (
            "bound", tuple((s.edge_id, s.fraction) for s in origins),
            tuple((s.edge_id, s.fraction) for s in destinations), self.max_duration_s,
            self.w_time, self.w_dist, self.w_exp)
        ahead = context.forecast_windows.get(key)
        if ahead is None:
            ahead = forecast_bound.ForecastBound(
                context, origins, destinations, self.w_time, self.w_dist, self.w_exp, self.edge_factors,
                self.max_duration_s, math.inf if known is None else known.g, price=None if timed else price)
            if key is not None:
                context.forecast_windows[key] = ahead
            context.stats.weighted_bound_searches += 1
        else:
            for route in ahead.routes.values():
                price(route)
        if known is not None and not self.edge_factors:
            offered.append(known)
        self.least = ahead.route_bound()
        context.stats.bound_seconds += time.perf_counter() - started
        return ahead, offered

    def run(self, origins: Sequence[Snap], destinations: Sequence[Snap]):
        graph, counters = self.graph, self.counters
        goals = {s.edge_id: s for s in destinations}
        check_loops = self.forbid_loops
        seconds_left, metres_left = self.context.lower_bounds(destinations)
        w_left, w_dist = self.w_left, self.w_dist
        stretch = 1.0 + self.tolerance
        timed = self.view.timed  # timed closures need the clock time of each node pass
        # Penalised searches get a bound that includes the penalties: far
        # tighter than the plain one along the penalised roads.
        cost_left = ahead = fallback = None
        if self.w_exp and math.isfinite(self.max_duration_s) and forecast_bound.applies(self.context):
            # With a loaded forecast the bound also knows the fog ahead.
            self.tolerated = self.tolerance > 0
            ahead, routes = self.look_ahead(origins, destinations)
            fallback = min(routes, key=lambda k: k.g, default=None)
        elif self.edge_factors:
            cost_left = self.context.weighted_bound(destinations, w_left, w_dist, self.edge_factors)
        limit = self.cost_cap if fallback is None else min(self.cost_cap, fallback.g)
        work = counters["expanded"] + (SETTLE_AFTER if self.tolerance and ahead is not None else math.inf)
        good_enough = max((1.0 + SETTLE_GAP) * self.least, self.least + SETTLE_COST)
        hops = None
        if self.resolution and not self.edge_factors and self.unknown_exposure == "avoid":
            hops = Hops.of(self.context)
        if hops is not None:
            w_time, w_exp = self.w_time, self.w_exp
            slot_s, until = hops.slot_s, hops.ends
            clock = (self.context.start - EPOCH).total_seconds() - hops.first_slot * slot_s
            until -= hops.first_slot * slot_s

        best: dict[tuple, _Label] = {}  # (edge, kind, time key) -> current label
        per_state: dict[tuple, int] = {}
        heap: list = []
        seq = 0

        def push(key, label: _Label, f: float) -> None:
            nonlocal seq
            if counters["pushed"] >= self.max_pushed:
                self.truncated = True
                return
            current = best.get(key)
            if current is not None:
                if label.t != current.t:
                    counters["approximate_merges"] += 1
                if (label.g, label.t) >= (current.g, current.t):
                    return
            else:
                state = key[:2]
                count = per_state.get(state, 0)
                if count >= self.max_labels_per_state or counters["labels"] >= self.max_labels:
                    self.truncated = True
                    return
                per_state[state] = count + 1
                counters["labels"] += 1
                counters["max_labels_at_state"] = max(counters["max_labels_at_state"], count + 1)
            best[key] = label
            heapq.heappush(heap, (f, label.g, label.t, seq, key, label))
            seq += 1
            counters["pushed"] += 1

        for snap in origins:
            # The road behind the origin counts as passed, unless the destination
            # lies behind the origin on this same road (then going round is needed).
            label = _Label(0.0, 0.0, None, snap.edge_id, START, snap, None, 0, {})
            push((snap.edge_id, START, self.time_key(0.0)), label, 0.0)

        while heap:
            if counters["expanded"] % 1024 == 0 and (time.perf_counter() > self.deadline or self.context.cancelled()):
                self.truncated = True
                return fallback
            f, _, _, _, key, label = heapq.heappop(heap)
            if best.get(key) is not label:
                continue  # superseded
            if counters["expanded"] >= work and fallback is not None and fallback.g <= good_enough:
                self.settled = True  # little left to gain, and slow to find
                return fallback
            if f >= limit and counters["expanded"]:
                # Everything left costs at least as much (within the tolerance).
                self.capped = fallback is None or self.cost_cap < fallback.g
                return fallback
            if ahead is not None and self.truncated:
                return fallback  # label cap: the best route known, reported as truncated
            if label.kind == GOAL:
                return label
            counters["expanded"] += 1
            g, t = label.g, label.t
            edge = graph.edges[label.edge]
            begin = label.snap.fraction if label.kind == START else 0.0

            goal = goals.get(label.edge)
            if goal is not None and goal.fraction >= begin:
                seconds = self.context.duration(edge, t, begin, goal.fraction)
                if t + seconds <= self.max_duration_s:  # horizon first: exposure only if it can count
                    c = self.cost(edge, t, begin, goal.fraction, seconds)
                    if c is not None:
                        g_goal = g + c
                        push((label.edge, GOAL, 0),
                             _Label(g_goal, t + seconds, label, label.edge, GOAL, goal, None, label.depth + 1, None),
                             g_goal)

            seconds, skipped = None, ()
            if hops is not None and label.kind == ENTERED:
                hop = hops[label.edge]
                if hop is not None:
                    free, metres, conditions, after, last = hop
                    entered = clock + t
                    slot = int(entered // slot_s)
                    if 0 <= slot < len(conditions):
                        slowness, rate = conditions[slot]
                        spent = free * slowness
                        if entered + spent < (slot + 1) * slot_s and entered + spent <= until:
                            seconds, skipped, edge = spent, after, last
            hopped = seconds is not None
            if not hopped:
                seconds = self.context.duration(edge, t, begin, 1.0)
            t_end = t + seconds
            node = edge.id.v
            remaining = seconds_left.get(node)
            if remaining is None or t_end + remaining > self.max_duration_s:
                counters["pruned_horizon"] += 1
                continue
            if ahead is not None:
                rest = ahead.remaining(node, t_end)
                if rest is None:
                    counters["pruned_horizon"] += 1
                    continue
            if not hopped:
                c = self.cost(edge, t, begin, 1.0, seconds)
                if c is None:
                    continue
            else:
                c = w_time * seconds + w_dist * metres
                if w_exp:
                    if rate is None:
                        counters["unknown_exposure_edges"] += 1
                        continue
                    c += w_exp * rate * seconds
            g_end = g + c
            if ahead is not None:
                f = g_end + stretch * rest
            elif cost_left is None:
                f = g_end + w_left * remaining + w_dist * metres_left[node]
            else:
                f = g_end + cost_left[node]
            at = self.context.at(t_end) if timed else None
            t_key = self.time_key(t_end)
            depth = label.depth + 1
            blocked = _loop_exits(self.context, label, node) if check_loops else None
            for nxt in self.view.successors(edge, at):
                if check_loops and ((blocked is not None and nxt.id in blocked)
                                    or _is_twin(graph.edges[label.first.edge], nxt)):
                    counters["pruned_loops"] += 1  # optional loop, or back over the origin road
                    continue
                child = _Label(g_end, t_end, label, nxt.id, ENTERED, None, node, depth, None, skipped)
                if depth % CHECKPOINT == 0:
                    child.nodes = child.path_nodes()
                push((nxt.id, ENTERED, t_key), child, f)
        return fallback


def time_dependent_route(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    origin: Coordinate,
    destination: Coordinate,
    departure: datetime,
    travel_time: TravelTimeProvider,
    exposure: ExposureEvaluator,
    weights: ObjectiveWeights,
    scales: ReferenceScales,
    *,
    max_snap_m: float = 250.0,
    origin_tiers: Sequence[Sequence[Snap]] | None = None,
    destination_tiers: Sequence[Sequence[Snap]] | None = None,
    **options,
) -> TimeDependentRoute:
    """One-off search; builds a ``SearchContext`` and calls ``search_route``.

    Use ``search_route`` with a shared context to run several searches.
    """
    context = SearchContext(graph, policy, travel_time, exposure, departure, origin, destination,
                            max_snap_m=max_snap_m, origin_tiers=origin_tiers,
                            destination_tiers=destination_tiers)
    return search_route(context, weights, scales, **options)


def search_route(
    context: SearchContext,
    weights: ObjectiveWeights,
    scales: ReferenceScales,
    *,
    time_resolution_s: float = DEFAULT_TIME_RESOLUTION_S,
    max_duration_s: float | None = None,
    max_labels_per_state: int = 256,
    max_labels: int = 5_000_000,
    max_pushed: int | None = None,
    timeout_s: float = 60.0,
    unknown_exposure: UnknownExposurePolicy = "avoid",
    unknown_penalty_per_s: float | None = None,
    allow_loops: bool = False,
    edge_factors: Mapping[EdgeId, float] | None = None,
    tolerance: float = 0.0,
    cost_cap: float = math.inf,
) -> TimeDependentRoute:
    """Least-``J`` feasible route from the context's origin at its departure.

    ``J`` uses ``weights`` and ``scales`` exactly as ``costs.objective`` does,
    summed edge by edge. The default ``time_resolution_s`` of 60 s is the
    bucketed approximation; pass 0 for the exact search. With
    ``unknown_exposure="avoid"`` (default) edges whose exposure is unknown are
    not driven when exposure is weighted; ``"penalize"`` charges
    ``unknown_penalty_per_s`` exposure units per second on them instead.
    Either way the route's replayed exposure stays unknown.

    Unless ``allow_loops``, a route passes a node again only to leave it in a
    direction not permitted at its previous pass, and never turns back over
    its origin road: a loop driven only to let fog clear is waiting in
    disguise, and waiting belongs at the origin (departure-time choice).

    ``edge_factors`` (each >= 1) multiply the cost of listed edges; used to
    steer away from earlier routes when generating alternatives. The returned
    ``cost`` then includes those penalties.

    ``tolerance`` (weighted A*) only acts when a loaded forecast is searched:
    the route may then cost up to that share more than the best one, before
    time buckets. Near-equal routes are common in light haze, and telling
    them apart is most of the work.

    ``cost_cap``: routes that cost this much or more are of no interest. The
    search stops once nothing cheaper is left (within the tolerance) and gives
    the best route it knows, or status ``capped``.
    """
    graph, start = context.graph, context.start
    if not (time_resolution_s >= 0):
        raise ValueError("time_resolution_s must be >= 0")
    if unknown_exposure not in ("avoid", "penalize"):
        raise ValueError(f"unknown exposure policy {unknown_exposure}")
    if unknown_exposure == "penalize" and not (
        unknown_penalty_per_s is not None and 0 <= unknown_penalty_per_s < math.inf
    ):
        raise ValueError("penalize needs a finite, nonnegative unknown_penalty_per_s")
    if not 0 <= tolerance < math.inf:
        raise ValueError("tolerance must be finite and >= 0")
    if edge_factors and any(not 1 <= f < math.inf for f in edge_factors.values()):
        raise ValueError("edge factors must be finite and >= 1")
    if max_duration_s is None:
        if weights.time == 0 and weights.distance == 0:
            raise ValueError("an exposure-only objective needs max_duration_s (zero-cost loops)")
        max_duration_s = math.inf

    time_invariant = (
        weights.exposure == 0
        and context.travel_time_invariant
        and not context.timed_closures
        # Under a horizon, the cheapest label must also be the earliest:
        and (math.isinf(max_duration_s) or weights.distance == 0)
    )
    if time_invariant:
        mode, resolution = "time-invariant", math.inf
    elif (weights.exposure == 0 and weights.distance == 0 and not edge_factors
          and context.travel_time_fifo and not context.timed_closures):
        mode, resolution = "fifo", math.inf
    elif time_resolution_s == 0:
        mode, resolution = "exact", 0.0
    elif math.isinf(time_resolution_s):
        mode, resolution = "node-only", math.inf
    else:
        mode, resolution = "bucketed", float(time_resolution_s)

    key = (weights, scales, mode, resolution, max_duration_s, max_labels_per_state, max_labels, max_pushed, unknown_exposure,
           unknown_penalty_per_s, allow_loops, tolerance, cost_cap,
           forecast_bound.applies(context), context.exposure_floor)
    if not edge_factors and key in context.results:
        done = context.results[key]
        return replace(done, stats=replace(done.stats, seconds=0.0))

    began = time.perf_counter()
    search = _Search(context, weights, scales, resolution, max_duration_s, max_labels_per_state,
                     max_labels, began + timeout_s, unknown_exposure, unknown_penalty_per_s or 0.0,
                     not allow_loops, edge_factors, tolerance, cost_cap)
    if max_pushed is not None:
        search.max_pushed = max_pushed

    def finish(path: PathResult, cost=None, arrival=None) -> TimeDependentRoute:
        gap = None
        if search.tolerated or search.least:
            gap = tolerance
            if cost is not None and (search.truncated or search.capped or search.settled):
                gap = cost / search.least - 1.0 if search.least > 0 else None
        stats = TimeDependentStats(mode, resolution, **search.counters, truncated=search.truncated,
                                   seconds=time.perf_counter() - began,
                                   tolerance=(max(tolerance, gap) if search.settled else tolerance)
                                   if search.tolerated else 0.0, gap=gap)
        result = TimeDependentRoute(path, cost, start, arrival, stats)
        if not edge_factors and not search.truncated:
            context.results[key] = result
        return result

    origin_tiers, destination_tiers = context.origin_tiers, context.destination_tiers
    if not origin_tiers:
        return finish(PathResult("origin_snap_failed"))
    if not destination_tiers:
        return finish(PathResult("destination_snap_failed"))
    if weights.exposure and unknown_exposure == "avoid":
        least = forecast_bound.least_known_drive(context)
        if math.isinf(least) or least > max_duration_s:  # every way through has an unknown stretch
            return finish(PathResult("no_route", warnings=tuple(graph.metadata.get("warnings", ()))))

    pairs = sorted(
        (o[0].distance_m + d[0].distance_m, i, j)
        for i, o in enumerate(origin_tiers)
        for j, d in enumerate(destination_tiers)
    )
    for _, i, j in pairs:
        if (i, j) in context.dead_pairs or context.trapped(i, j) or forecast_bound.out_of_reach(
                context, origin_tiers[i], destination_tiers[j], max_duration_s):
            continue
        before = dict(search.counters)
        found = search.run(origin_tiers[i], destination_tiers[j])
        if found is None:
            if search.truncated or search.capped:
                break
            # With static feasibility and nothing pruned for reasons that depend on
            # the route taken, exhausting the search proves the pair unreachable.
            if not context.timed_closures and all(
                    search.counters[k] == before[k]
                    for k in ("pruned_horizon", "unknown_exposure_edges", "pruned_loops")):
                context.dead_pairs.add((i, j))
            continue
        edges = found.edges()
        origin_snap, destination_snap = found.origin(), found.snap
        cost, arrival_s = found.g, found.t
        if isinstance(found, _Label) and found.hopped():
            exact = search.priced(PathResult("ok", tuple(edges), origin_snap, destination_snap))
            if exact is not None:
                cost, arrival_s = exact.g, exact.t
        warnings = set(graph.metadata.get("warnings", ()))
        if i or j:
            warnings.add("nearest road unreachable (connectivity, limits or unknown exposure);"
                         " snapped to a farther road")
        if mode == "bucketed":
            warnings.add(f"approximate: time-bucketed search ({resolution:g} s buckets,"
                         f" {search.counters['approximate_merges']} merges); may not be optimal")
        if search.tolerated:
            warnings.add("approximate: a search ended with little left to gain" if search.settled else
                         f"approximate: a search may miss the best route by up to {tolerance:.0%}")
        if search.truncated:
            warnings.add("search truncated by label or time limits; may not be optimal")
        if mode == "node-only":
            warnings.add("node-only labels; not valid for time-dependent costs")
        path = PathResult("ok", tuple(edges), origin_snap, destination_snap,
                          path_length_m(graph, edges, origin_snap, destination_snap), tuple(sorted(warnings)))
        if not search.truncated:
            context.remember(path)
        return finish(path, cost, start + timedelta(seconds=arrival_s))
    status = "truncated" if search.truncated else "capped" if search.capped else "no_route"
    return finish(PathResult(status, warnings=tuple(graph.metadata.get("warnings", ()))))


def tree_route(context: SearchContext, weights: ObjectiveWeights, scales: ReferenceScales, *, max_duration_s: float,
               edge_factors: Mapping[EdgeId, float] | None = None) -> TimeDependentRoute:
    """A good feasible route without a search: the best one the forecast-aware
    bound's own shortest-path trees contain, at its exact cost.

    For alternatives, which need to be different and reasonable rather than
    optimal. ``stats.gap`` says how far from optimal it can be. Needs a loaded
    forecast (``forecast_bound.applies``) and a weight on exposure.
    """
    began = time.perf_counter()
    origin_tiers, destination_tiers = context.origin_tiers, context.destination_tiers
    search = _Search(context, weights, scales, math.inf, max_duration_s, 1, 0, math.inf, "avoid", 0.0, True,
                     edge_factors, 0.0)
    best = None
    for _, i, j in sorted((o[0].distance_m + d[0].distance_m, i, j) for i, o in enumerate(context.origin_tiers)
                          for j, d in enumerate(context.destination_tiers)):
        if (i, j) in context.dead_pairs or context.trapped(i, j) or forecast_bound.out_of_reach(
                context, origin_tiers[i], destination_tiers[j], max_duration_s):
            continue
        for _ in range(TREE_REPAIRS + 1):
            search.banned.clear()
            _, routes = search.look_ahead(context.origin_tiers[i], context.destination_tiers[j])
            best = min(routes, key=lambda k: k.g, default=None)
            if best is not None or not search.banned:
                break
            # The trees ignore turn restrictions: steer round the broken turns.
            search.edge_factors = {**search.edge_factors, **dict.fromkeys(search.banned, TREE_DETOUR)}
        if math.isfinite(search.least):
            break  # connected; farther roads are no better
    stats = TimeDependentStats("trees", 0.0, **search.counters, truncated=True, seconds=time.perf_counter() - began,
                               gap=best.g / search.least - 1.0 if best is not None and search.least > 0 else None)
    if best is None:
        return TimeDependentRoute(PathResult("no_route"), None, context.start, None, stats)
    path = replace(best.path, length_m=path_length_m(context.graph, best.path.edges, best.path.origin,
                                                     best.path.destination))
    return TimeDependentRoute(path, best.g, context.start, context.start + timedelta(seconds=best.t), stats)
