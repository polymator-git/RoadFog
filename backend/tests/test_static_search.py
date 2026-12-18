"""P3: static Dijkstra and A* versus an independent NetworkX oracle."""

import random
from datetime import datetime, timezone

import networkx as nx
import pytest

from conftest import build_town, coordinate, make_edge, midpoint
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from pathfinding.schemas import Closure, Coordinate, EdgeId, RoadNode, TurnRestriction, VehicleProfile
from pathfinding.search.reference import reference_cost
from pathfinding.search.static import (
    HEURISTIC_SAFETY, DistanceCost, FeasibleView, FreeFlowTimeCost, astar, dijkstra, static_route,
)
from pathfinding.travel_time import FreeFlowTravelTime
from pathfinding.traversal import route_geometry, snap_tiers, validate_path

CAR = FeasibilityPolicy()
DIST = DistanceCost()
DEPART = datetime(2026, 12, 20, tzinfo=timezone.utc)


def edge_cost_sum(graph, path, cost):
    last = len(path.edges) - 1
    total = 0.0
    for i, e in enumerate(path.edges):
        a = path.origin.fraction if i == 0 else 0.0
        b = path.destination.fraction if i == last else 1.0
        total += (b - a) * cost.edge_cost(graph.edges[e])
    return total


def oracle(graph, policy, origin, destination, cost, max_snap_m=250.0):
    o = snap_tiers(graph, policy, origin, max_snap_m, None)
    d = snap_tiers(graph, policy, destination, max_snap_m, None)
    if not o or not d:
        return None
    return reference_cost(graph, policy, o[0], d[0], cost)


def check_route(graph, policy, origin, destination, cost, max_snap_m=250.0):
    """Both algorithms agree with the oracle and with an independent replay."""
    expected = oracle(graph, policy, origin, destination, cost, max_snap_m)
    results = [
        f(graph, policy, origin, destination, cost, max_snap_m=max_snap_m)
        for f in (dijkstra, astar)
    ]
    for r in results:
        if expected is None:
            assert r.cost is None or r.path.warnings  # only a farther snap tier may connect
            continue
        assert r.path.status == "ok"
        assert r.cost == pytest.approx(expected, rel=1e-9, abs=1e-6)
        assert edge_cost_sum(graph, r.path, cost) == pytest.approx(r.cost, rel=1e-9, abs=1e-6)
        assert validate_path(graph, policy, r.path.edges) == []
    return results


# --- feasibility equivalence ---

def views():
    gate = build_town(node_tags={2: {"barrier": "gate"}})
    turns = build_town(restrictions=[
        TurnRestriction("no", 12, 2, 23, "no_straight_on"),
        TurnRestriction("only", 45, 5, 56, "only_straight_on"),
    ])
    closed = FeasibilityPolicy(closures=[Closure(edge_ids=frozenset({EdgeId(2, 3, 0)}))])
    return [
        (build_town(), CAR), (gate, CAR), (turns, CAR), (build_town(), closed),
        (turns, FeasibilityPolicy(allow_u_turns=True)),
        (random_graph(3), CAR), (random_graph(4), FeasibilityPolicy(VehicleProfile("hgv", height_m=4))),
    ]


@pytest.mark.parametrize("case", range(7))
def test_feasible_view_matches_policy_exactly(case):
    graph, policy = views()[case]
    view = FeasibleView(graph, policy)
    for incoming in graph.edges.values():
        expected = [
            o for o in graph.out_edges(incoming.id.v)
            if policy.check_edge(o).allowed and policy.check_transition(graph, incoming, o).allowed
        ]
        assert view.successors(incoming) == expected


# --- town cases ---

def test_distance_and_time_on_town(town):
    for cost in (DIST, FreeFlowTimeCost(town)):
        check_route(town, CAR, midpoint(1, 4), midpoint(5, 6), cost)


def test_parallel_edges_chosen_by_objective():
    fast_bend = build_town(edge_tags={120: {"maxspeed": "100"}})
    by_distance = dijkstra(fast_bend, CAR, coordinate(1), coordinate(2), DIST, max_snap_m=10)
    by_time = dijkstra(fast_bend, CAR, coordinate(1), coordinate(2), FreeFlowTimeCost(fast_bend), max_snap_m=10)
    assert EdgeId(1, 2, 0) in by_distance.path.edges
    assert EdgeId(1, 2, 1) in by_time.path.edges


def test_turn_restriction_needs_edge_state():
    rule = TurnRestriction("no", 12, 2, 23, "no_straight_on")
    town = build_town(restrictions=[rule])
    origin, destination = Coordinate(28.0, 77.0005), midpoint(2, 3)
    result, _ = check_route(town, CAR, origin, destination, DIST)
    edges = result.path.edges
    assert (EdgeId(1, 2, 0), EdgeId(2, 3, 0)) not in zip(edges, edges[1:])
    illegal = town.edges[EdgeId(1, 2, 0)].length_m + town.edges[EdgeId(2, 3, 0)].length_m / 2
    assert result.cost > illegal  # the legal route is longer than the banned shortcut
    # A node-based search cannot represent the rule and returns an illegal path.
    g = nx.DiGraph()
    for e in town.edges.values():
        if not g.has_edge(*e.id[:2]) or g[e.id.u][e.id.v]["w"] > e.length_m:
            g.add_edge(e.id.u, e.id.v, w=e.length_m)
    node_path = nx.dijkstra_path(g, 1, 2, weight="w")
    assert node_path == [1, 2]
    assert validate_path(town, CAR, (EdgeId(1, 2, 0), EdgeId(2, 3, 0)))


def test_partial_edges_same_edge_and_behind(town):
    ahead = dijkstra(town, CAR, Coordinate(28.003, 77.01), Coordinate(28.007, 77.01), DIST)
    edge = town.edges[EdgeId(2, 5, 0)]
    assert ahead.path.edges == (EdgeId(2, 5, 0),)
    assert ahead.cost == pytest.approx(0.4 * edge.length_m, rel=0.01)
    behind = check_route(town, CAR, Coordinate(28.007, 77.01), Coordinate(28.003, 77.01), DIST)
    assert behind[0].path.edges[0] == behind[0].path.edges[-1] == EdgeId(2, 5, 0)


def test_unreachable_and_snap_failures(town):
    assert dijkstra(town, CAR, midpoint(1, 2), midpoint(8, 9), DIST).path.status == "no_route"
    far = Coordinate(29, 78)
    assert astar(town, CAR, far, midpoint(1, 2), DIST).path.status == "origin_snap_failed"
    assert astar(town, CAR, midpoint(1, 2), far, DIST).path.status == "destination_snap_failed"
    with pytest.raises(ValueError):
        static_route(town, CAR, midpoint(1, 2), midpoint(2, 3), DIST, algorithm="bfs")


def test_time_cost_matches_evaluated_duration(town):
    cost = FreeFlowTimeCost(town)
    result = astar(town, CAR, midpoint(1, 4), midpoint(5, 6), cost)
    evaluated = evaluate_route(town, result.path, DEPART, FreeFlowTravelTime(), ClearExposure())
    assert evaluated.metrics.drive_s == pytest.approx(result.cost)
    assert evaluated.metrics.length_m == pytest.approx(result.path.length_m)


def test_geometry_reconstruction(town):
    result = dijkstra(town, CAR, midpoint(1, 4), midpoint(5, 6), DIST)
    line = route_geometry(town, result.path)
    assert line[0] == pytest.approx(result.path.origin.point, abs=1e-7)
    assert line[-1] == pytest.approx(result.path.destination.point, abs=1e-7)
    length = sum(haversine_m(a, b) for a, b in zip(line, line[1:]))
    assert length == pytest.approx(result.path.length_m, rel=1e-3)


# --- randomized comparison with the oracle ---

def random_graph(seed, size=7):
    rng = random.Random(seed)
    positions = {}
    for r in range(size):
        for c in range(size):
            positions[r * size + c] = (28 + r * 0.005 + rng.uniform(-0.001, 0.001),
                                       77 + c * 0.005 + rng.uniform(-0.001, 0.001))
    node_tags = {n: {"barrier": "gate"} for n in positions if rng.random() < 0.05}
    nodes = [RoadNode(n, *p, node_tags.get(n, {})) for n, p in positions.items()]
    pairs = []
    for r in range(size):
        for c in range(size):
            n = r * size + c
            if c + 1 < size:
                pairs.append((n, n + 1))
            if r + 1 < size:
                pairs.append((n, n + size))
    edges, way = [], 1000
    classes = ["primary", "secondary", "residential", "service"]
    for u, v in pairs:
        for key in range(1 + (rng.random() < 0.15)):
            if rng.random() < 0.1:
                continue
            way += 1
            a, b = Coordinate(*positions[u]), Coordinate(*positions[v])
            bend = Coordinate((a.lat + b.lat) / 2 + rng.uniform(-0.002, 0.002),
                              (a.lon + b.lon) / 2 + rng.uniform(-0.002, 0.002))
            pts = (a, bend, b) if key or rng.random() < 0.3 else (a, b)
            tags = {}
            if rng.random() < 0.5:
                tags["maxspeed"] = str(rng.choice([30, 50, 70, 90]))
            if rng.random() < 0.05:
                tags["access"] = "private"
            if rng.random() < 0.05:
                tags["maxheight"] = "3.5"
            cls = rng.choice(classes)
            direction = rng.choices([0, 1, -1], [6, 1, 1])[0]
            length = sum(haversine_m(p, q) for p, q in zip(pts, pts[1:]))
            if direction >= 0:
                edges.append(make_raw(u, v, key, length, pts, cls, way, tags))
            if direction <= 0:
                edges.append(make_raw(v, u, key, length, pts[::-1], cls, way, tags))
    restrictions = []
    by_node = {}
    for e in edges:
        by_node.setdefault(e.id.v, []).append(e)
    for via, incoming in by_node.items():
        if rng.random() < 0.3:
            src = rng.choice(incoming)
            outgoing = [e for e in edges if e.id.u == via]
            if outgoing:
                dst = rng.choice(outgoing)
                kind = rng.choice(["no", "no", "only"])
                restrictions.append(TurnRestriction(kind, src.way_ids[0], via, dst.way_ids[0], f"{kind}_turn"))
    return RoadGraph(nodes, edges, restrictions)


def make_raw(u, v, key, length, pts, cls, way, tags):
    from pathfinding.schemas import RoadEdge
    return RoadEdge(EdgeId(u, v, key), length, tuple(pts), cls, (way,), tags)


def random_point(rng):
    return Coordinate(28 + rng.uniform(0, 0.03), 77 + rng.uniform(0, 0.03))


@pytest.mark.parametrize("seed", range(40))
def test_random_graphs_match_oracle(seed):
    rng = random.Random(1000 + seed)
    graph = random_graph(seed)
    policy = rng.choice([CAR, FeasibilityPolicy(VehicleProfile("hgv", height_m=4.0)),
                         FeasibilityPolicy(allow_u_turns=True)])
    for _ in range(3):
        o, d = random_point(rng), random_point(rng)
        for cost in (DIST, FreeFlowTimeCost(graph)):
            check_route(graph, policy, o, d, cost, max_snap_m=600)


def test_astar_heuristic_is_admissible_and_saves_work():
    saved = 0
    for seed in range(15):
        rng = random.Random(seed)
        graph = random_graph(seed, size=9)
        for cost in (DIST, FreeFlowTimeCost(graph)):
            o, d = random_point(rng), random_point(rng)
            a = astar(graph, CAR, o, d, cost, max_snap_m=600)
            b = dijkstra(graph, CAR, o, d, cost, max_snap_m=600)
            if a.cost is None:
                continue
            saved += b.stats.expanded - a.stats.expanded
            # h never exceeds the true remaining cost at any state of the optimal path.
            target = a.path.destination.point
            remaining = a.cost
            for i, e in enumerate(a.path.edges):
                edge = graph.edges[e]
                start = a.path.origin.point if i == 0 else Coordinate(*edge.geometry[0])
                h = HEURISTIC_SAFETY * cost.per_metre_bound * haversine_m(start, target)
                assert h <= remaining + 1e-6
                begin = a.path.origin.fraction if i == 0 else 0.0
                end = a.path.destination.fraction if i == len(a.path.edges) - 1 else 1.0
                remaining -= (end - begin) * cost.edge_cost(edge)
            assert remaining == pytest.approx(0, abs=1e-6)
    assert saved > 0
