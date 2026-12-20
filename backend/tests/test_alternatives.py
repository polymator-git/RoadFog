"""P5: alternative route candidates, verification, diversity and reuse."""

import pytest

from pathfinding.alternatives import TIE_BREAK, Preferences, _dominates, generate_alternatives, overlap
from pathfinding.costs import DetourBounds, ObjectiveWeights
from pathfinding.evaluation import evaluate_route
from pathfinding.forecast import FogZone, SyntheticFogExposure
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from pathfinding.schemas import Coordinate, EdgeId, RoadEdge, RoadNode, TurnRestriction
from pathfinding.search.context import SearchContext
from pathfinding.search.reference import exhaustive_time_dependent
from pathfinding.search.static import FreeFlowTimeCost, astar
from test_multiobjective import scenario
from test_time_dependent import CAR, DEPART, FOG, FORK_DESTINATION, FORK_ORIGIN, FREE, IDS, at, fork_graph


def fork_context(exposure=FOG):
    return SearchContext(fork_graph(), CAR, FREE, exposure, DEPART, FORK_ORIGIN, FORK_DESTINATION)


def by_role(result, role):
    return next(c for c in result.candidates if role in c.roles)


def uses_detour(candidate):
    return IDS["A"] in [e.u for e in candidate.path.edges]


def test_fork_candidates_and_roles():
    context = fork_context()
    result = generate_alternatives(context, Preferences(time_resolution_s=0))
    assert result.status == "ok"
    fastest = result.candidates[0]
    assert "fastest" in fastest.roles and "shortest" in fastest.roles and not uses_detour(fastest)
    clear = by_role(result, "lowest_exposure")
    assert uses_detour(clear) and "balanced" in clear.roles
    assert clear.metrics.exposure == 0 < fastest.metrics.exposure
    assert len(result.candidates) == 2
    assert clear.extra_s > 0 and clear.exposure_change < 0
    assert "min" in clear.explanation and "exposure 0" in clear.explanation
    for c in result.candidates:
        assert c.evaluation.valid and c.metrics.drive_s <= result.horizon_s
        assert not c.approximate
    assert result.scales.time_s == pytest.approx(fastest.metrics.drive_s)


def test_detour_limit_excludes_slow_clear_route():
    result = generate_alternatives(fork_context(), Preferences(detour=DetourBounds(max_extra_ratio=0.1),
                                                                time_resolution_s=0))
    assert len(result.candidates) == 1
    assert {"fastest", "lowest_exposure", "balanced", "shortest"} <= set(result.candidates[0].roles)


def test_default_search_is_reported_approximate():
    result = generate_alternatives(fork_context())
    assert any(w.startswith("approximate") for w in result.warnings)
    assert any("not every Pareto-optimal route" in w for w in result.warnings)


def test_shared_context_computes_bounds_once_and_reuses_exposure():
    context = fork_context()
    generate_alternatives(context, Preferences(time_resolution_s=0, extra_alternatives=3, pareto=True,
                                               pareto_resolution_s=0))
    assert context.stats.bound_searches == 2  # one destination tier: seconds and metres
    assert context.stats.exposure_hits > 0


def test_overlap_measure():
    result = generate_alternatives(fork_context(), Preferences(time_resolution_s=0))
    fast, clear = result.candidates
    assert overlap(fast.evaluation, fast.evaluation) == 1.0
    shared = overlap(fast.evaluation, clear.evaluation)
    assert 0 < shared < 1  # both use P-S, X-T and T-Q
    assert shared == pytest.approx(overlap(clear.evaluation, fast.evaluation))


def test_overlap_filter_rejects_near_duplicates_but_keeps_lowest_exposure():
    result = generate_alternatives(fork_context(), Preferences(time_resolution_s=0, max_overlap=0.3))
    assert len(result.candidates) == 2  # the clear detour overlaps ~40% but is the lowest-exposure route
    assert "lowest_exposure" in result.candidates[1].roles
    # A distinct third route that overlaps too much is rejected, with the reason.
    more = generate_alternatives(fork_context(), Preferences(time_resolution_s=0, max_overlap=0.3,
                                                             extra_alternatives=3))
    assert all("overlap" in r.reason or "no route" in r.reason or "dominated" in r.reason
               for r in more.rejected)


def test_pareto_option_adds_frontier():
    result = generate_alternatives(fork_context(), Preferences(time_resolution_s=0, pareto=True,
                                                               pareto_resolution_s=0))
    roles = {r for c in result.candidates for r in c.roles}
    assert "pareto" in roles and len(result.candidates) == 2


def test_unknown_exposure_on_fastest():
    gap = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(330))],
                               gaps=[(Coordinate(28.0, 77.005), 150.0)])  # on the direct road
    result = generate_alternatives(fork_context(gap), Preferences(time_resolution_s=0))
    fastest = result.candidates[0]
    assert fastest.metrics.exposure is None and "unknown" in fastest.explanation
    clear = by_role(result, "lowest_exposure")
    assert uses_detour(clear) and clear.metrics.exposure == 0
    assert any("unknown exposure" in w for w in result.warnings)


def test_preferences_need_a_detour_bound():
    with pytest.raises(ValueError):
        Preferences(detour=DetourBounds())


@pytest.mark.parametrize("seed", range(30))
def test_random_candidates_are_verified_diverse_and_exact_where_claimed(seed):
    case = scenario(seed)
    if case is None:
        pytest.skip("no snap or unreachable")
    graph, policy, context, fog, _, o, d = case
    prefs = Preferences(time_resolution_s=0, extra_alternatives=2)
    result = generate_alternatives(context, prefs)
    assert result.status == "ok"
    fastest = result.candidates[0]
    assert "fastest" in fastest.roles
    static = astar(graph, policy, context.origin, context.destination, FreeFlowTimeCost(graph),
                   origin_tiers=context.origin_tiers, destination_tiers=context.destination_tiers)
    assert fastest.metrics.drive_s == pytest.approx(static.cost, rel=1e-9)
    for c in result.candidates:
        replay = evaluate_route(graph, c.path, DEPART, FREE, fog, policy=policy)
        assert replay.valid and replay.metrics == c.metrics
        assert c.metrics.drive_s <= result.horizon_s + 1e-6
    rest = result.candidates[1:]
    for i, a in enumerate(rest):
        for b in result.candidates[:1] + rest[:i]:
            if "lowest_exposure" not in a.roles:
                assert overlap(a.evaluation, b.evaluation) <= prefs.max_overlap + 1e-9
            if a.roles != ("alternative",):  # another road may be worse on every count, and says so
                assert not _dominates(b, a)
    # With exact searches, lowest exposure is the true minimum within the horizon.
    lowest = by_role(result, "lowest_exposure")
    weights = ObjectiveWeights(time=TIE_BREAK, exposure=1.0)
    best = exhaustive_time_dependent(graph, policy, o, d, DEPART, FREE, fog, weights, result.scales,
                                     max_duration_s=result.horizon_s, max_paths=2_000_000)
    assert best is not None
    found = weights.time * lowest.metrics.drive_s / result.scales.time_s + lowest.metrics.exposure / result.scales.exposure
    assert found == pytest.approx(best[0], rel=1e-9, abs=1e-9)


# --- different roads ---

def highways(*bulges, forbid=None):
    """Roads from west to east that share only their ends; the k-th bows out by ``bulges[k]`` degrees."""
    nodes = {1: Coordinate(28.0, 77.0), 2: Coordinate(28.0, 77.01), 3: Coordinate(28.0, 77.19), 4: Coordinate(28.0, 77.2)}
    roads = [(1, 2, 1), (3, 4, 2)]
    for k, bulge in enumerate(bulges):
        a, b = 10 * (k + 1), 10 * (k + 1) + 1
        nodes[a], nodes[b] = Coordinate(28.0 + bulge, 77.06), Coordinate(28.0 + bulge, 77.14)
        roads += [(2, a, 100 + k), (a, b, 100 + k), (b, 3, 100 + k)]
    edges = []
    for u, v, way in roads:
        length = haversine_m(nodes[u], nodes[v])
        edges += [RoadEdge(EdgeId(a, b, 0), length, (nodes[a], nodes[b]), "primary", (way,), {"name": f"Road {way}"})
                  for a, b in ((u, v), (v, u))]
    turns = [] if forbid is None else [TurnRestriction("no", 1, 2, forbid, "no_left_turn", frozenset(), None)]
    return RoadGraph([RoadNode(n, *c, {}) for n, c in nodes.items()], edges, turns)


def drive_highways(graph, minutes=60.0, **options):
    fog = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.1), 60_000.0, 1.0, None, None)])  # everywhere
    context = SearchContext(graph, CAR, FREE, fog, DEPART, Coordinate(28.0, 77.002), Coordinate(28.0, 77.198))
    return generate_alternatives(context, Preferences(time_resolution_s=0, detour=DetourBounds(max_extra_s=60 * minutes),
                                                      **options))


def ways(candidate):
    return {e.u // 10 for e in candidate.path.edges if e.u >= 10}


def test_slower_longer_foggier_roads_are_still_offered_when_they_are_different():
    result = drive_highways(highways(0.0, 0.02, -0.04, 0.2))
    assert [ways(c) for c in result.candidates] == [{1}, {2}, {3}]
    fastest, *others = result.candidates
    for c in others:
        assert c.roles == ("alternative",) and c.evaluation.valid and _dominates(fastest, c)
        assert overlap(c.evaluation, fastest.evaluation) < 0.2
    assert (result.choices.wanted, result.choices.found, result.choices.reason) == (3, 3, None)


def test_the_detour_limit_is_named_with_what_it_would_take():
    graph = highways(0.0, 0.2)
    short = drive_highways(graph, minutes=10)
    assert len(short.candidates) == 1 and short.choices.reason == "detour_limit"
    assert short.choices.next_extra_s > 600
    assert any("exceeds the detour limit" in r.reason for r in short.rejected)
    enough = drive_highways(graph, minutes=short.choices.next_extra_s / 60 + 0.01)
    assert [ways(c) for c in enough.candidates] == [{1}, {2}]
    assert enough.candidates[1].extra_s == pytest.approx(short.choices.next_extra_s)


def test_one_road_only_and_near_repeats_are_told_apart():
    assert drive_highways(highways(0.0)).choices.reason == "no_other_road"
    alike = drive_highways(highways(0.0, 0.02), max_overlap=0.05)  # the shared ends alone are more than that
    assert len(alike.candidates) == 1 and alike.choices.reason == "similar_only"


def test_a_forbidden_turn_is_never_proposed():
    result = drive_highways(highways(0.0, 0.02, -0.04, forbid=101))
    assert [ways(c) for c in result.candidates] == [{1}, {3}]
    assert all(c.evaluation.valid for c in result.candidates)


def test_at_most_max_routes_and_the_best_stay():
    graph = highways(0.0, 0.02, -0.03, 0.035)
    assert len(drive_highways(graph, extra_alternatives=5).candidates) == 4
    three = drive_highways(graph, extra_alternatives=5, max_routes=3)
    assert len(three.candidates) == 3 and "fastest" in three.candidates[0].roles
    assert three.choices.reason is None
    one = drive_highways(graph, max_routes=1)
    assert len(one.candidates) == 1 and "fastest" in one.candidates[0].roles


def test_no_extras_asked_for_means_no_reason_given():
    result = drive_highways(highways(0.0, 0.02), extra_alternatives=0)
    assert len(result.candidates) == 1 and result.choices.reason is None
