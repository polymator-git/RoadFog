"""Static shortest paths: Dijkstra and A* over edge states.

A label belongs to the edge the vehicle is on, not to a node, because turn
restrictions and the U-turn rule depend on the incoming edge. States are
``(edge_id, START)`` (on the origin edge, from the origin point),
``(edge_id, ENTERED)`` (entered at the edge's start) and ``(edge_id, GOAL)``
(reached the destination on this edge). Costs are static and nonnegative;
the clock plays no part, so this is not a time-dependent search.

Optimality holds only within the loaded graph and the chosen snap
candidates: a corridor graph may omit the globally best road.
"""

import heapq
import math
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, Sequence

from ..feasibility import FeasibilityPolicy
from ..geo import haversine_m
from ..graph import RoadGraph
from ..schemas import Coordinate, EdgeId, PathResult, RoadEdge, Snap
from ..travel_time import FreeFlowTravelTime
from ..traversal import path_length_m, snap_tiers

START, ENTERED, GOAL = 0, 1, 2
# Shrinks the straight-line bound slightly: snap fractions come from a local
# planar projection, so a partial edge can be a hair shorter than its chord.
HEURISTIC_SAFETY = 0.99


class StaticCost(Protocol):
    name: str
    per_metre_bound: float  # cost per metre of straight-line distance never exceeded downward

    def edge_cost(self, edge: RoadEdge) -> float:
        """Cost of the whole edge (positive, finite). Partial edges scale linearly."""
        ...


class DistanceCost:
    name = "distance"
    per_metre_bound = 1.0  # edge length >= chord (lengths are great-circle sums)

    def edge_cost(self, edge: RoadEdge) -> float:
        return edge.length_m


class FreeFlowTimeCost:
    """Seconds at free-flow speed. The bound uses the fastest edge in the graph."""

    name = "time"

    def __init__(self, graph: RoadGraph, travel_time: FreeFlowTravelTime | None = None):
        self.travel_time = travel_time or FreeFlowTravelTime()
        self._speed = {eid: self.travel_time.speed_kph(e)[0] / 3.6 for eid, e in graph.edges.items()}
        self.per_metre_bound = 1.0 / max(self._speed.values(), default=self.travel_time.max_speed_mps)

    def edge_cost(self, edge: RoadEdge) -> float:
        speed = self._speed.get(edge.id)
        if speed is None:
            speed = self.travel_time.speed_kph(edge)[0] / 3.6
        return edge.length_m / speed


class FeasibleView:
    """Cached feasibility for one policy and one moment.

    ``successors`` must agree with ``FeasibilityPolicy.check_edge`` followed by
    ``check_transition``; the tests check that equivalence exhaustively.
    """

    def __init__(self, graph: RoadGraph, policy: FeasibilityPolicy, at: datetime | None = None):
        self.graph, self.policy, self.at = graph, policy, at
        # Without closures only the tags and class decide, and few combinations exist.
        self._by_tags = type(policy) is FeasibilityPolicy and not policy.closures
        self._edge_ok: dict = {}  # edge id, or (id of its tags, class) -> allowed
        self._out: dict[int, list[RoadEdge]] = {}
        self._next: dict[EdgeId, list[RoadEdge]] = {}

    def edge_allowed(self, edge: RoadEdge) -> bool:
        key = (id(edge.tags), edge.road_class) if self._by_tags else edge.id
        ok = self._edge_ok.get(key)
        if ok is None:
            ok = self._edge_ok[key] = self.policy.check_edge(edge, self.at).allowed
        return ok

    def _allowed_out(self, node: int) -> list[RoadEdge]:
        out = self._out.get(node)
        if out is None:
            at = self.graph.nodes[node]
            if (self._by_tags and not at.tags) or self.policy.check_node(at, self.at).allowed:
                out = [o for o in self.graph.out_edges(node) if self.edge_allowed(o)]
            else:
                out = []
            self._out[node] = out
        return out

    def successors(self, incoming: RoadEdge) -> list[RoadEdge]:
        onward = self._next.get(incoming.id)
        if onward is None:
            onward = self._next[incoming.id] = self._successors(incoming)
        return onward

    def _successors(self, incoming: RoadEdge) -> list[RoadEdge]:
        node = incoming.id.v
        candidates = self._allowed_out(node)
        if node in self.graph.restrictions_at:
            candidates = [o for o in candidates if self.policy.check_turn(self.graph, incoming, o).allowed]
        if not self.policy.allow_u_turns:
            through = [o for o in candidates if o.id.v != incoming.id.u]
            if through:
                return through
        return candidates


@dataclass(frozen=True)
class SearchStats:
    algorithm: str
    objective: str
    expanded: int       # states taken from the queue and expanded
    pushed: int
    max_frontier: int
    seconds: float      # search only; excludes graph loading and snapping


@dataclass(frozen=True)
class StaticRoute:
    path: PathResult
    cost: float | None  # in the objective's units (metres or seconds)
    stats: SearchStats


def _best_first(graph, view, cost, origins, destinations, use_heuristic, counters):
    goals = {s.edge_id: s for s in destinations}
    targets = [s.point for s in destinations]

    def h(point: Coordinate) -> float:
        if not use_heuristic:
            return 0.0
        return HEURISTIC_SAFETY * cost.per_metre_bound * min(haversine_m(point, t) for t in targets)

    node_h: dict[int, float] = {}
    best: dict[tuple, float] = {}
    parent: dict[tuple, tuple | None] = {}
    starts = {s.edge_id: s for s in origins}
    heap: list = []
    seq = 0
    for snap in origins:
        state = (snap.edge_id, START)
        best[state], parent[state] = 0.0, None
        heap.append((h(snap.point), seq, 0.0, state))
        seq += 1
    heapq.heapify(heap)

    while heap:
        counters["max_frontier"] = max(counters["max_frontier"], len(heap))
        _, _, g, state = heapq.heappop(heap)
        if g > best.get(state, math.inf):
            continue  # stale entry
        edge_id, kind = state
        if kind == GOAL:
            return state, g, parent, starts, goals
        counters["expanded"] += 1
        edge = graph.edges[edge_id]
        full = cost.edge_cost(edge)
        begin = starts[edge_id].fraction if kind == START else 0.0

        goal = goals.get(edge_id)
        if goal is not None and goal.fraction >= begin:
            g_goal = g + (goal.fraction - begin) * full
            target = (edge_id, GOAL)
            if g_goal < best.get(target, math.inf):
                best[target], parent[target] = g_goal, state
                heapq.heappush(heap, (g_goal, seq, g_goal, target))
                seq += 1
                counters["pushed"] += 1

        g_end = g + (1.0 - begin) * full
        node = edge.id.v
        h_node = node_h.get(node)
        if h_node is None:
            n = graph.nodes[node]
            h_node = node_h[node] = h(Coordinate(n.lat, n.lon))
        for nxt in view.successors(edge):
            target = (nxt.id, ENTERED)
            if g_end < best.get(target, math.inf):
                best[target], parent[target] = g_end, state
                heapq.heappush(heap, (g_end + h_node, seq, g_end, target))
                seq += 1
                counters["pushed"] += 1
    return None


def static_route(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    origin: Coordinate,
    destination: Coordinate,
    cost: StaticCost,
    *,
    algorithm: str = "astar",
    at: datetime | None = None,
    max_snap_m: float = 250.0,
    origin_tiers: Sequence[Sequence[Snap]] | None = None,
    destination_tiers: Sequence[Sequence[Snap]] | None = None,
) -> StaticRoute:
    """Least-cost feasible route under ``cost``. ``algorithm``: dijkstra | astar.

    ``at`` fixes which timed closures apply for the whole search. Snap
    candidates are tried nearest-first; precomputed tiers can be passed in.
    """
    if algorithm not in ("dijkstra", "astar"):
        raise ValueError(f"unknown algorithm {algorithm}")
    if origin_tiers is None:
        origin_tiers = snap_tiers(graph, policy, origin, max_snap_m, at)
    if destination_tiers is None:
        destination_tiers = snap_tiers(graph, policy, destination, max_snap_m, at)
    counters = {"expanded": 0, "pushed": 0, "max_frontier": 0}
    started = time.perf_counter()

    def stats():
        return SearchStats(algorithm, cost.name, counters["expanded"], counters["pushed"],
                           counters["max_frontier"], time.perf_counter() - started)

    if not origin_tiers:
        return StaticRoute(PathResult("origin_snap_failed"), None, stats())
    if not destination_tiers:
        return StaticRoute(PathResult("destination_snap_failed"), None, stats())

    view = FeasibleView(graph, policy, at)
    pairs = sorted(
        (o[0].distance_m + d[0].distance_m, i, j)
        for i, o in enumerate(origin_tiers)
        for j, d in enumerate(destination_tiers)
    )
    for _, i, j in pairs:
        found = _best_first(graph, view, cost, origin_tiers[i], destination_tiers[j],
                            algorithm == "astar", counters)
        if found is None:
            continue
        state, total, parent, starts, goals = found
        edges: list[EdgeId] = []
        node = parent[state]  # skip the GOAL marker
        while node is not None:
            edges.append(node[0])
            node = parent[node]
        edges.reverse()
        origin_snap, destination_snap = starts[edges[0]], goals[edges[-1]]
        warnings = set(graph.metadata.get("warnings", ()))
        if i or j:
            warnings.add("nearest road not connected; snapped to a farther road")
        for edge_id in edges:
            warnings.update(policy.check_edge(graph.edges[edge_id], at).warnings)
        path = PathResult(
            "ok", tuple(edges), origin_snap, destination_snap,
            path_length_m(graph, edges, origin_snap, destination_snap), tuple(sorted(warnings)),
        )
        return StaticRoute(path, total, stats())
    return StaticRoute(PathResult("no_route", warnings=tuple(graph.metadata.get("warnings", ()))), None, stats())


def dijkstra(graph, policy, origin, destination, cost, **kwargs) -> StaticRoute:
    return static_route(graph, policy, origin, destination, cost, algorithm="dijkstra", **kwargs)


def astar(graph, policy, origin, destination, cost, **kwargs) -> StaticRoute:
    return static_route(graph, policy, origin, destination, cost, algorithm="astar", **kwargs)
