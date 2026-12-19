"""Feasibility-aware connectivity and independent path validation.

The search here is breadth-first over edge states: it proves a route exists and
returns the one with fewest edges. It is NOT shortest or fastest routing.
"""

from collections import deque
from datetime import datetime
from typing import Sequence

from .feasibility import FeasibilityPolicy
from .graph import RoadGraph
from .geo import sub_geometry
from .schemas import Coordinate, EdgeId, PathResult, Snap

SNAP_TIE_M = 5.0
MAX_SNAP_TIERS = 5


def snap_tiers(graph, policy, point, max_snap_m, at, pieces=None) -> list[list[Snap]]:
    """Feasible candidates grouped by near-equal distance; only on the given
    connected ``pieces`` of the network, if any are named."""
    tiers: list[list[Snap]] = []
    for snap in graph.nearest_edges(point, max_snap_m):
        if pieces is not None and graph.piece_of(snap.edge_id) not in pieces:
            continue
        if not policy.check_edge(graph.edges[snap.edge_id], at).allowed:
            continue
        if tiers and snap.distance_m - tiers[-1][0].distance_m <= SNAP_TIE_M:
            tiers[-1].append(snap)
        elif len(tiers) < MAX_SNAP_TIERS:
            tiers.append([snap])
        else:
            break
    return tiers


def _search(graph, policy, origins, destinations, at):
    """Return ``(edge_ids, origin_snap, destination_snap)`` or ``None``."""
    goals = {snap.edge_id: snap for snap in destinations}
    starts = {snap.edge_id: snap for snap in origins}

    for edge_id, start in starts.items():
        goal = goals.get(edge_id)
        if goal and goal.fraction >= start.fraction:
            return (edge_id,), start, goal

    # Items are linked lists (edge_id, parent). Start edges are deliberately not
    # marked visited, so a destination behind the origin is reached by a loop.
    queue = deque((edge_id, None) for edge_id in starts)
    visited: set[EdgeId] = set()
    while queue:
        item = queue.popleft()
        incoming = graph.edges[item[0]]
        for outgoing in graph.out_edges(incoming.id.v):
            if outgoing.id in visited:
                continue
            if not policy.check_edge(outgoing, at).allowed:
                continue
            if not policy.check_transition(graph, incoming, outgoing, at).allowed:
                continue
            visited.add(outgoing.id)
            child = (outgoing.id, item)
            if outgoing.id in goals:
                path = []
                while child:
                    path.append(child[0])
                    child = child[1]
                path.reverse()
                return tuple(path), starts[path[0]], goals[path[-1]]
            queue.append(child)
    return None


def path_length_m(graph: RoadGraph, edges, origin: Snap, destination: Snap) -> float:
    """Driven length, counting only the used part of the end edges."""
    total = sum(graph.edges[e].length_m for e in edges)
    total -= origin.fraction * graph.edges[edges[0]].length_m
    total -= (1 - destination.fraction) * graph.edges[edges[-1]].length_m
    return total


def find_feasible_path(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    origin: Coordinate,
    destination: Coordinate,
    *,
    at: datetime | None = None,
    max_snap_m: float = 250.0,
) -> PathResult:
    """Snap both ends to usable roads and find any legal connection.

    ``at`` selects which timed closures apply, for the whole path.
    """
    origin_tiers = snap_tiers(graph, policy, origin, max_snap_m, at)
    if not origin_tiers:
        return PathResult("origin_snap_failed")
    destination_tiers = snap_tiers(graph, policy, destination, max_snap_m, at)
    if not destination_tiers:
        return PathResult("destination_snap_failed")

    pairs = sorted(
        (
            (o[0].distance_m + d[0].distance_m, i, j)
            for i, o in enumerate(origin_tiers)
            for j, d in enumerate(destination_tiers)
        )
    )
    for _, i, j in pairs:
        found = _search(graph, policy, origin_tiers[i], destination_tiers[j], at)
        if not found:
            continue
        edges, start, goal = found
        warnings = set(graph.metadata.get("warnings", ()))
        if i or j:
            warnings.add("nearest road not connected; snapped to a farther road")
        for edge_id in edges:
            warnings.update(policy.check_edge(graph.edges[edge_id], at).warnings)
        return PathResult(
            "ok", edges, start, goal,
            path_length_m(graph, edges, start, goal), tuple(sorted(warnings)),
        )

    return PathResult("no_route", warnings=tuple(graph.metadata.get("warnings", ())))


def validate_path(
    graph: RoadGraph,
    policy: FeasibilityPolicy,
    edges: Sequence[EdgeId],
    *,
    at: datetime | None = None,
    entry_times: Sequence[datetime] | None = None,
) -> list[str]:
    """Replay an edge sequence; an empty list means no violation was found.

    With ``entry_times``, each edge and the turn onto it are checked at the
    time the vehicle enters it; otherwise everything is checked at ``at``.
    """
    if entry_times is not None and len(entry_times) != len(edges):
        raise ValueError("one entry time per edge is required")
    problems: list[str] = []
    previous = None
    for i, edge_id in enumerate(edges):
        if entry_times is not None:
            at = entry_times[i]
        edge = graph.edges.get(edge_id)
        if edge is None:
            problems.append(f"unknown edge {edge_id}")
            previous = None
            continue
        problems += [f"{edge_id}: {r}" for r in policy.check_edge(edge, at).reasons]
        if previous is not None:
            verdict = policy.check_transition(graph, previous, edge, at)
            problems += [f"{previous.id}->{edge_id}: {r}" for r in verdict.reasons]
        previous = edge
    return problems


def route_geometry(graph: RoadGraph, path: PathResult, offsets: list[int] | None = None) -> list[Coordinate]:
    """Driven polyline from the origin snap to the destination snap.

    If ``offsets`` is a list, the index in the polyline where each edge's
    stretch starts is appended to it (one per edge).
    """
    points: list[Coordinate] = []
    last = len(path.edges) - 1
    for i, edge_id in enumerate(path.edges):
        a = path.origin.fraction if i == 0 else 0.0
        b = path.destination.fraction if i == last else 1.0
        piece = sub_geometry(graph.edges[edge_id].geometry, a, b)
        if points and points[-1] == piece[0]:
            piece = piece[1:]
            if offsets is not None:
                offsets.append(len(points) - 1)
        elif offsets is not None:
            offsets.append(len(points))
        points.extend(piece)
    return points
