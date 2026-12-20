"""Oracles: NetworkX for static search (independent of ``FeasibleView``), and
exhaustive enumeration for time-dependent search.

Builds the full edge-state graph with ``FeasibilityPolicy.check_edge`` and
``check_transition`` called directly, then runs ``nx.dijkstra_path_length``.
Slow and memory-hungry by design; for verification only.
"""

from datetime import datetime
from typing import Sequence

import networkx as nx

from ..feasibility import FeasibilityPolicy
from ..graph import RoadGraph
from ..schemas import Snap
from ..travel_time import seconds_between
from .static import StaticCost

SOURCE, SINK = "source", "sink"


def reference_cost(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    origins: Sequence[Snap],
    destinations: Sequence[Snap],
    cost: StaticCost,
    *,
    at: datetime | None = None,
) -> float | None:
    """Least cost from any origin snap to any destination snap, or ``None``."""
    allowed = {eid for eid, e in graph.edges.items() if policy.check_edge(e, at).allowed}
    goals = {s.edge_id: s for s in destinations}
    g = nx.DiGraph()

    def add(a, b, weight):
        if not g.has_edge(a, b) or g[a][b]["weight"] > weight:
            g.add_edge(a, b, weight=weight)

    def expand(state, begin):
        edge_id = state[0]
        edge = graph.edges[edge_id]
        full = cost.edge_cost(edge)
        goal = goals.get(edge_id)
        if goal is not None and goal.fraction >= begin:
            add(state, SINK, (goal.fraction - begin) * full)
        for nxt in graph.out_edges(edge.id.v):
            if nxt.id in allowed and policy.check_transition(graph, edge, nxt, at).allowed:
                add(state, (nxt.id, "entered"), (1 - begin) * full)

    for snap in origins:
        if snap.edge_id in allowed:
            add(SOURCE, (snap.edge_id, "start"), 0.0)
            expand((snap.edge_id, "start"), snap.fraction)
    for edge_id in allowed:
        expand((edge_id, "entered"), 0.0)
    try:
        return nx.dijkstra_path_length(g, SOURCE, SINK, weight="weight")
    except (nx.NetworkXNoPath, nx.NodeNotFound):
        return None


def enumerate_routes(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    origins: Sequence[Snap],
    destinations: Sequence[Snap],
    departure: datetime,
    travel_time,
    exposure,
    *,
    max_duration_s: float,
    allow_loops: bool = False,
    max_paths: int = 200_000,
):
    """Yield ``(edges, RouteEvaluation)`` for every valid route within the horizon.

    Enumerates every edge sequence from an origin snap to a destination snap
    whose drive time stays within ``max_duration_s``, following raw
    connectivity only. Each complete sequence is judged solely by
    ``evaluate_route`` and ``validate_path`` at its replayed entry times.
    Without ``allow_loops`` a node may be passed again only to leave it by an
    edge that was not permitted (``check_edge`` and ``check_transition``) at
    the previous pass, and the origin road may not be driven back over (its
    reverse, same OSM way). For small graphs.
    """
    from datetime import timedelta

    from ..evaluation import evaluate_route
    from ..schemas import PathResult
    from ..traversal import path_length_m

    goals = {s.edge_id: s for s in destinations}
    found = []
    enumerated = 0

    def consider(edges, origin, goal):
        path = PathResult("ok", tuple(edges), origin, goal, path_length_m(graph, edges, origin, goal))
        result = evaluate_route(graph, path, departure, travel_time, exposure, policy=policy)
        if not result.problems and result.metrics.drive_s <= max_duration_s:
            found.append((tuple(edges), result))

    def walk(edges, origin, elapsed, begin, passed):
        nonlocal enumerated
        enumerated += 1
        if enumerated > max_paths:
            raise RuntimeError("oracle path budget exceeded; use a smaller instance")
        edge = graph.edges[edges[-1]]
        goal = goals.get(edge.id)
        if goal is not None and goal.fraction >= begin:
            consider(edges, origin, goal)
        entry = departure + timedelta(seconds=elapsed)
        end = elapsed + seconds_between(travel_time, edge, entry, begin, 1.0)
        if end > max_duration_s:
            return
        node = edge.id.v
        blocked = set()
        if not allow_loops and node in passed:
            before, when = passed[node]
            at = departure + timedelta(seconds=when)
            blocked = {o.id for o in graph.out_edges(node)
                       if policy.check_edge(o, at).allowed
                       and policy.check_transition(graph, graph.edges[before], o, at).allowed}
        first = graph.edges[edges[0]]
        for nxt in graph.out_edges(node):
            if not allow_loops and (nxt.id in blocked or (
                    (nxt.id.u, nxt.id.v) == (first.id.v, first.id.u) and nxt.way_ids == first.way_ids)):
                continue  # optional loop, or back over the origin road
            walk(edges + [nxt.id], origin, end, 0.0, {**passed, node: (edge.id, end)})

    for snap in origins:
        if policy.check_edge(graph.edges[snap.edge_id], departure).allowed:
            walk([snap.edge_id], snap, 0.0, snap.fraction, {})
    return found


def exhaustive_time_dependent(graph, policy, origins, destinations, departure, travel_time, exposure,
                              weights, scales, **bounds):
    """Exact oracle for single-objective time-dependent search on small graphs.

    Routes with unknown exposure are unrankable when exposure is weighted.
    Returns ``(J, edges)`` of the best, or ``None``.
    """
    from ..costs import objective

    best = None
    for edges, result in enumerate_routes(graph, policy, origins, destinations, departure,
                                          travel_time, exposure, **bounds):
        score = objective(result.metrics, weights, scales)
        if score.rankable and (best is None or score.value < best[0]):
            best = (score.value, edges)
    return best


def exhaustive_pareto(graph, policy, origins, destinations, departure, travel_time, exposure, **bounds):
    """Exact Pareto frontier of (drive seconds, metres, exposure) on small graphs.

    Routes with unknown exposure are left out. Vectors are compared with an
    absolute ``tolerance`` per objective (microsecond-rounded timestamps make
    equal physical routes differ slightly); the lexicographically smallest of
    near-equal vectors is kept. Returns the sorted frontier.
    """
    tolerance = bounds.pop("tolerance", 1e-6)
    vectors = sorted({
        (r.metrics.drive_s, r.metrics.length_m, r.metrics.exposure)
        for _, r in enumerate_routes(graph, policy, origins, destinations, departure,
                                     travel_time, exposure, **bounds)
        if r.metrics.exposure is not None
    })
    frontier = []
    for v in vectors:
        if not any(all(x <= y + tolerance for x, y in zip(w, v)) for w in frontier):
            frontier.append(v)
    return frontier


def dominates(a, b, tolerance: float = 1e-6) -> bool:
    """``a`` is no worse than ``b`` in every component and better in one,
    beyond ``tolerance``."""
    return all(x <= y + tolerance for x, y in zip(a, b)) and any(x < y - tolerance for x, y in zip(a, b))
