"""P5: Pareto search versus exact frontiers from exhaustive enumeration."""

import random

import pytest

from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import FogZone, SyntheticFogExposure
from pathfinding.schemas import Coordinate
from pathfinding.search.context import SearchContext
from pathfinding.search.multiobjective import pareto_routes
from pathfinding.search.reference import dominates, exhaustive_pareto
from pathfinding.search.static import FreeFlowTimeCost, astar
from pathfinding.traversal import snap_tiers
from test_static_search import random_graph
from test_time_dependent import (
    CAR, DEPART, FOG, FORK_DESTINATION, FORK_ORIGIN, FREE, IDS, at, fork_graph, random_fog,
    random_point_on_grid,
)


def same_vectors(found, expected):
    assert len(found) == len(expected), (found, expected)
    for a, b in zip(sorted(found), sorted(expected)):
        assert a == pytest.approx(b, rel=1e-9, abs=1e-9)


def check_routes(context, result, horizon):
    """Each route replays to its vector, is valid, and none dominates another."""
    vectors = []
    for route in result.routes:
        replay = evaluate_route(context.graph, route.path, DEPART, FREE, context.exposure, policy=context.policy)
        assert replay.problems == ()
        assert replay.arrival == route.arrival
        assert replay.metrics.drive_s <= horizon
        assert (replay.metrics.drive_s, replay.metrics.length_m, replay.metrics.exposure) == pytest.approx(
            route.vector, rel=1e-9, abs=1e-9)
        vectors.append(route.vector)
    for a in vectors:
        assert not any(dominates(b, a) for b in vectors)
    return vectors


def test_fork_frontier_has_fast_foggy_and_slow_clear():
    graph = fork_graph()
    context = SearchContext(graph, CAR, FREE, FOG, DEPART, FORK_ORIGIN, FORK_DESTINATION)
    result = pareto_routes(context, max_duration_s=900)
    assert result.status == "ok" and result.stats.mode == "exact" and result.stats.exact
    vectors = check_routes(context, result, 900)
    assert len(vectors) == 2
    fast, clear = result.routes
    assert fast.exposure > 0 and clear.exposure == 0
    assert IDS["A"] in [e.u for e in clear.path.edges]
    o = context.origin_tiers[0]
    d = context.destination_tiers[0]
    same_vectors(vectors, exhaustive_pareto(graph, CAR, o, d, DEPART, FREE, FOG, max_duration_s=900))


def test_horizon_cuts_frontier():
    graph = fork_graph()
    context = SearchContext(graph, CAR, FREE, FOG, DEPART, FORK_ORIGIN, FORK_DESTINATION)
    tight = pareto_routes(context, max_duration_s=500)  # the detour takes ~535 s
    assert [r.exposure > 0 for r in tight.routes] == [True]


def scenario(seed, invariant=False):
    rng = random.Random(900 + seed)
    graph = random_graph(seed, size=4 + seed % 2)
    policy = rng.choice([CAR, FeasibilityPolicy(allow_u_turns=True)])
    op, dp = random_point_on_grid(rng), random_point_on_grid(rng)
    o = snap_tiers(graph, policy, op, 600, DEPART)
    d = snap_tiers(graph, policy, dp, 600, DEPART)
    if not o or not d:
        return None
    fastest = astar(graph, policy, op, dp, FreeFlowTimeCost(graph), origin_tiers=o[:1], destination_tiers=d[:1])
    if fastest.cost is None:
        return None
    horizon = 1.6 * fastest.cost + 30
    if invariant:
        fog = SyntheticFogExposure([FogZone(random_point_on_grid(rng), rng.uniform(150, 500), rng.uniform(0.5, 3))
                                    for _ in range(rng.randint(1, 3))], spacing_m=100)
    else:
        fog = random_fog(rng, horizon)
    context = SearchContext(graph, policy, FREE, fog, DEPART, op, dp, origin_tiers=o[:1], destination_tiers=d[:1])
    return graph, policy, context, fog, horizon, o[0], d[0]


@pytest.mark.parametrize("seed", range(40))
@pytest.mark.parametrize("invariant", [False, True])
def test_random_frontiers_match_exhaustive(seed, invariant):
    case = scenario(seed, invariant)
    if case is None:
        pytest.skip("no snap or unreachable")
    graph, policy, context, fog, horizon, o, d = case
    expected = exhaustive_pareto(graph, policy, o, d, DEPART, FREE, fog, max_duration_s=horizon,
                                 max_paths=2_000_000)
    result = pareto_routes(context, max_duration_s=horizon)
    assert result.stats.mode == ("time-invariant" if invariant else "exact")
    assert result.stats.exact
    same_vectors(check_routes(context, result, horizon), expected)


@pytest.mark.parametrize("seed", range(20))
def test_bucketed_frontier_is_sound_and_flagged(seed):
    case = scenario(seed)
    if case is None:
        pytest.skip("no snap or unreachable")
    graph, policy, context, fog, horizon, o, d = case
    expected = exhaustive_pareto(graph, policy, o, d, DEPART, FREE, fog, max_duration_s=horizon,
                                 max_paths=2_000_000)
    result = pareto_routes(context, max_duration_s=horizon, time_resolution_s=60)
    assert result.stats.mode == "bucketed"
    assert any(w.startswith("approximate") for w in result.warnings)
    vectors = check_routes(context, result, horizon)
    # Every route found is a real route; none beats the true frontier.
    for v in vectors:
        assert not any(dominates(v, e) for e in expected)


def test_truncation_reported():
    graph = fork_graph()
    context = SearchContext(graph, CAR, FREE, FOG, DEPART, FORK_ORIGIN, FORK_DESTINATION)
    capped = pareto_routes(context, max_duration_s=900, max_routes=1)
    assert len(capped.routes) == 1 and capped.stats.truncated and not capped.stats.exact
    assert any("truncated" in w for w in capped.warnings)
    tiny = pareto_routes(context, max_duration_s=900, max_labels=2)
    assert tiny.stats.truncated


def test_unknown_exposure_never_on_frontier():
    graph = fork_graph()
    gap = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(330))],
                               gaps=[(Coordinate(28.005, 77.005), 150.0)])  # on the detour
    context = SearchContext(graph, CAR, FREE, gap, DEPART, FORK_ORIGIN, FORK_DESTINATION)
    result = pareto_routes(context, max_duration_s=900)
    assert all(IDS["A"] not in [e.u for e in r.path.edges] for r in result.routes)
    assert result.stats.unknown_exposure_edges > 0


@pytest.mark.parametrize("seed", range(10))
def test_epsilon_tolerance_is_sound_and_flagged(seed):
    case = scenario(seed, False)
    if case is None:
        pytest.skip("no snap or unreachable")
    graph, policy, context, fog, horizon, o, d = case
    result = pareto_routes(context, max_duration_s=horizon, tolerance=(30.0, 100.0, 10.0))
    assert not result.stats.exact
    assert any("epsilon-Pareto" in w for w in result.warnings)
    assert result.routes
    for r in result.routes:
        replay = evaluate_route(graph, r.path, DEPART, FREE, fog, policy=policy)
        assert replay.valid and r.drive_s <= horizon + 1e-6
        assert (replay.metrics.drive_s, replay.metrics.length_m, replay.metrics.exposure) == pytest.approx(r.vector)


def test_tolerance_must_be_finite():
    context = SearchContext(fork_graph(), CAR, FREE, FOG, DEPART, FORK_ORIGIN, FORK_DESTINATION)
    with pytest.raises(ValueError):
        pareto_routes(context, max_duration_s=600, tolerance=(1.0, float("inf"), 0.0))
