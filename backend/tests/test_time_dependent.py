"""P4: time-dependent search versus node-only labels and an exhaustive oracle."""

import math
import random
from datetime import datetime, timedelta, timezone

import pytest

from pathfinding.costs import ObjectiveWeights, ReferenceScales, objective
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure, FogZone, SyntheticFogExposure
from pathfinding.graph import RoadGraph
from pathfinding.schemas import Closure, Coordinate, EdgeId, RoadNode
from pathfinding.search.reference import exhaustive_time_dependent
from pathfinding.search.static import FreeFlowTimeCost, astar
from pathfinding.search.time_dependent import time_dependent_route
from pathfinding.travel_time import FreeFlowTravelTime
from pathfinding.traversal import snap_tiers
from test_static_search import random_graph

CAR = FeasibilityPolicy()
FREE = FreeFlowTravelTime()
DEPART = datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc)
SCALES = ReferenceScales(time_s=400.0, distance_m=2_000.0, exposure=10.0)
TIME_AND_FOG = ObjectiveWeights(time=1.0, exposure=1.0)


def at(seconds: float) -> datetime:
    return DEPART + timedelta(seconds=seconds)


# --- A crafted case: only the later arrival misses the fog --------------------
#
#            A
#          /   \            detour S-A-X arrives at X about 100 s later
#   P --- S ----- X --- T --- Q
#                   fog on X-T until FOG_END
#
FORK = {
    "P": (28.0, 76.995), "S": (28.0, 77.0), "A": (28.005, 77.005),
    "X": (28.0, 77.01), "T": (28.0, 77.02), "Q": (28.0, 77.025),
}
IDS = {name: i for i, name in enumerate(FORK, start=1)}
FOG_END = 330.0  # seconds after departure: the direct route reaches the fog ~265 s, the detour ~355 s


def fork_graph():
    nodes = [RoadNode(IDS[n], *p) for n, p in FORK.items()]
    edges, way = [], 0
    for a, b in [("P", "S"), ("S", "X"), ("S", "A"), ("A", "X"), ("X", "T"), ("T", "Q")]:
        way += 1
        edges.append(_edge(a, b, way))
        edges.append(_edge(b, a, way))
    return RoadGraph(nodes, edges)


def _edge(a, b, way):
    from pathfinding.schemas import RoadEdge
    from pathfinding.geo import haversine_m
    pa, pb = Coordinate(*FORK[a]), Coordinate(*FORK[b])
    return RoadEdge(EdgeId(IDS[a], IDS[b], 0), haversine_m(pa, pb), (pa, pb), "residential", (way,), {})


FORK_ORIGIN = Coordinate(28.0, 76.9975)       # on P-S
FORK_DESTINATION = Coordinate(28.0, 77.0225)  # on T-Q
FOG = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(FOG_END))])  # X-T only


def route(graph, exposure, weights=TIME_AND_FOG, origin=FORK_ORIGIN, destination=FORK_DESTINATION,
          policy=CAR, **kwargs):
    kwargs.setdefault("time_resolution_s", 0.0)  # exact unless a test asks otherwise
    return time_dependent_route(graph, policy, origin, destination, DEPART, FREE, exposure,
                                weights, SCALES, **kwargs)


def replay(graph, result, exposure, policy=CAR, weights=TIME_AND_FOG):
    """Independent replay: same times, valid, and the same objective."""
    evaluation = evaluate_route(graph, result.path, DEPART, FREE, exposure, policy=policy)
    assert evaluation.problems == ()
    assert evaluation.arrival == result.arrival
    score = objective(evaluation.metrics, weights, SCALES)
    if score.rankable:
        assert score.value == pytest.approx(result.cost, rel=1e-9, abs=1e-9)
    return evaluation


def nodes_of(result):
    return [e.u for e in result.path.edges] + [result.path.edges[-1].v]


def test_later_arrival_avoids_fog_window():
    graph = fork_graph()
    exact = route(graph, FOG)
    assert exact.path.status == "ok" and exact.stats.exact
    assert IDS["A"] in nodes_of(exact)  # took the detour
    evaluation = replay(graph, exact, FOG)
    assert evaluation.metrics.exposure == 0

    # The direct road reaches X earlier and more cheaply, then drives into fog.
    direct = astar(graph, CAR, FORK_ORIGIN, FORK_DESTINATION, FreeFlowTimeCost(graph))
    assert IDS["A"] not in [e.u for e in direct.path.edges]
    direct_eval = evaluate_route(graph, direct.path, DEPART, FREE, FOG)
    assert direct_eval.metrics.exposure > 0
    assert direct_eval.metrics.drive_s < evaluation.metrics.drive_s


def test_node_only_labels_get_it_wrong():
    graph = fork_graph()
    exact = route(graph, FOG)
    node_only = route(graph, FOG, time_resolution_s=math.inf)
    assert node_only.stats.mode == "node-only" and node_only.stats.approximate_merges > 0
    assert IDS["A"] not in nodes_of(node_only)
    assert node_only.cost > exact.cost + 1.0
    replay(graph, node_only, FOG)  # its reported cost is still that path's true cost
    assert any("node-only" in w for w in node_only.path.warnings)


def test_matches_exhaustive_oracle_on_fork():
    graph = fork_graph()
    exact = route(graph, FOG, max_duration_s=900)
    o = snap_tiers(graph, CAR, FORK_ORIGIN, 250, DEPART)[0]
    d = snap_tiers(graph, CAR, FORK_DESTINATION, 250, DEPART)[0]
    best = exhaustive_time_dependent(graph, CAR, o, d, DEPART, FREE, FOG, TIME_AND_FOG, SCALES,
                                     max_duration_s=900)
    assert best[0] == pytest.approx(exact.cost, rel=1e-9)
    assert best[1] == exact.path.edges


def test_bucketing_is_reported_and_measurable():
    graph = fork_graph()
    exact = route(graph, FOG)
    coarse = route(graph, FOG, time_resolution_s=600)  # both arrivals at X share a bucket
    assert coarse.stats.mode == "bucketed" and coarse.stats.approximate_merges > 0
    assert not coarse.stats.exact
    assert coarse.cost >= exact.cost
    assert any("bucketed" in w for w in coarse.path.warnings)
    fine = route(graph, FOG, time_resolution_s=10)
    assert fine.cost == pytest.approx(exact.cost)


def test_timed_closure_checked_on_entry():
    graph = fork_graph()
    closed = FeasibilityPolicy(closures=[Closure(
        edge_ids=frozenset({EdgeId(IDS["X"], IDS["T"], 0)}), start=DEPART, end=at(260),
    )])
    result = route(graph, ClearExposure(), policy=closed)
    assert result.path.status == "ok"
    assert IDS["A"] in nodes_of(result)  # only the late arrival may enter X-T
    replay(graph, result, ClearExposure(), policy=closed)


# --- Baseline recovery and unknown forecasts ---------------------------------

def test_no_fog_recovers_static_baseline(town):
    origin, destination = Coordinate(28.0, 77.0005), Coordinate(28.01, 77.0195)
    static = astar(town, CAR, origin, destination, FreeFlowTimeCost(town))
    time_only = ObjectiveWeights(time=1.0)
    collapsed = time_dependent_route(town, CAR, origin, destination, DEPART, FREE, ClearExposure(),
                                     time_only, SCALES)
    assert collapsed.stats.mode == "time-invariant"
    assert collapsed.cost == pytest.approx(static.cost / SCALES.time_s, rel=1e-12)
    assert collapsed.path.edges == static.path.edges
    clear = time_dependent_route(town, CAR, origin, destination, DEPART, FREE, ClearExposure(),
                                 TIME_AND_FOG, SCALES, time_resolution_s=0)
    assert clear.stats.mode == "exact"
    assert clear.cost == pytest.approx(static.cost / SCALES.time_s, rel=1e-12)
    replay(town, clear, ClearExposure())


def test_unknown_exposure_is_avoided_not_zero():
    graph = fork_graph()
    gap_on_direct = SyntheticFogExposure(gaps=[(Coordinate(28.0, 77.005), 150.0)])
    result = route(graph, gap_on_direct)
    assert IDS["A"] in nodes_of(result) and result.stats.unknown_exposure_edges > 0
    assert replay(graph, result, gap_on_direct).metrics.exposure_status == "ok"

    gap_at_end = SyntheticFogExposure(gaps=[(FORK_DESTINATION, 400.0)])  # covers T too
    assert route(graph, gap_at_end).path.status == "no_route"
    # Unweighted exposure is not evaluated, so gaps do not matter.
    assert route(graph, gap_at_end, weights=ObjectiveWeights(time=1.0)).path.status == "ok"

    penalized = route(graph, gap_at_end, unknown_exposure="penalize", unknown_penalty_per_s=1.0)
    assert penalized.path.status == "ok"
    evaluation = replay(graph, penalized, gap_at_end)
    assert evaluation.metrics.exposure is None  # still unknown, not zero
    with pytest.raises(ValueError):
        route(graph, gap_at_end, unknown_exposure="penalize")


def test_forecast_horizon_ends_before_arrival():
    graph = fork_graph()
    short = SyntheticFogExposure(horizon=(DEPART, at(200)))
    assert route(graph, short).path.status == "no_route"
    assert route(graph, SyntheticFogExposure(horizon=(DEPART, at(3600)))).path.status == "ok"


def test_bounds_and_truncation():
    graph = fork_graph()
    assert route(graph, FOG, max_duration_s=100).path.status == "no_route"
    tiny = route(graph, FOG, max_labels=3)
    assert tiny.stats.truncated and not tiny.stats.exact
    assert tiny.path.status in ("truncated", "ok")
    with pytest.raises(ValueError, match="max_duration_s"):
        route(graph, FOG, weights=ObjectiveWeights(time=0, exposure=1.0))
    exposure_only = route(graph, FOG, weights=ObjectiveWeights(time=0, exposure=1.0), max_duration_s=900)
    assert exposure_only.path.status == "ok"
    replay(graph, exposure_only, FOG, weights=ObjectiveWeights(time=0, exposure=1.0))


def test_requires_aware_departure(town):
    with pytest.raises(ValueError):
        time_dependent_route(town, CAR, Coordinate(28, 77), Coordinate(28.01, 77.02),
                             datetime(2026, 12, 20), FREE, ClearExposure(), TIME_AND_FOG, SCALES)


# --- Randomised comparison with the exhaustive oracle ------------------------

def random_fog(rng, horizon_s):
    zones = []
    for _ in range(rng.randint(1, 3)):
        start = rng.uniform(0, horizon_s * 0.6)
        zones.append(FogZone(random_point_on_grid(rng), rng.uniform(150, 500), rng.uniform(0.5, 3),
                             at(start), at(start + rng.uniform(30, horizon_s * 0.5))))
    return SyntheticFogExposure(zones, spacing_m=100)


def random_point_on_grid(rng):
    return Coordinate(28 + rng.uniform(0, 0.015), 77 + rng.uniform(0, 0.015))


@pytest.mark.parametrize("seed", range(40))
def test_random_graphs_match_exhaustive_oracle(seed):
    rng = random.Random(500 + seed)
    graph = random_graph(seed, size=4 + seed % 2)
    policy = rng.choice([CAR, FeasibilityPolicy(allow_u_turns=True)])
    weights = rng.choice([TIME_AND_FOG, ObjectiveWeights(time=1, distance=0.5, exposure=3),
                          ObjectiveWeights(time=0.2, exposure=1)])
    o_point, d_point = random_point_on_grid(rng), random_point_on_grid(rng)
    o = snap_tiers(graph, policy, o_point, 600, DEPART)
    d = snap_tiers(graph, policy, d_point, 600, DEPART)
    if not o or not d:
        pytest.skip("no snap")
    fastest = astar(graph, policy, o_point, d_point, FreeFlowTimeCost(graph),
                    origin_tiers=o[:1], destination_tiers=d[:1])
    if fastest.cost is None:
        pytest.skip("unreachable")
    horizon = 1.5 * fastest.cost + 30
    fog = random_fog(rng, horizon)
    expected = exhaustive_time_dependent(graph, policy, o[0], d[0], DEPART, FREE, fog, weights, SCALES,
                                         max_duration_s=horizon)
    result = time_dependent_route(graph, policy, o_point, d_point, DEPART, FREE, fog, weights, SCALES,
                                  max_duration_s=horizon, origin_tiers=o[:1], destination_tiers=d[:1],
                                  time_resolution_s=0)
    assert expected is not None  # the fastest route is within the horizon
    assert result.stats.exact
    assert result.cost == pytest.approx(expected[0], rel=1e-9, abs=1e-12)
    replay(graph, result, fog, policy=policy, weights=weights)
    for resolution in (30.0, math.inf):
        approx = time_dependent_route(graph, policy, o_point, d_point, DEPART, FREE, fog, weights, SCALES,
                                      max_duration_s=horizon, time_resolution_s=resolution,
                                      origin_tiers=o[:1], destination_tiers=d[:1])
        if approx.path.status == "ok":
            assert approx.cost >= expected[0] - 1e-9  # never better than the optimum
            replay(graph, approx, fog, policy=policy, weights=weights)
            if approx.stats.approximate_merges == 0:
                assert approx.cost == pytest.approx(expected[0], rel=1e-9, abs=1e-12)


def test_default_is_bucketed_and_says_so():
    graph = fork_graph()
    result = time_dependent_route(graph, CAR, FORK_ORIGIN, FORK_DESTINATION, DEPART, FREE, FOG,
                                  TIME_AND_FOG, SCALES)
    assert result.stats.mode == "bucketed" and result.stats.time_resolution_s == 60
    assert any(w.startswith("approximate: time-bucketed") for w in result.path.warnings)
