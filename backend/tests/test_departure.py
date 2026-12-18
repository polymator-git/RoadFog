"""P6: joint departure-time and route optimisation."""

import math
import random
from datetime import timedelta

import pytest

from pathfinding.costs import DetourBounds, ObjectiveWeights, objective
from pathfinding.departure import DepartureOptions, DepartureWindow, optimise_departure
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure, FogZone, SyntheticFogExposure
from pathfinding.schemas import Closure, Coordinate
from pathfinding.search.context import SearchContext
from pathfinding.search.time_dependent import search_route
from test_static_search import random_graph
from test_time_dependent import (
    CAR, DEPART, FOG, FORK_DESTINATION, FORK_ORIGIN, FREE, IDS, at, fork_graph, random_fog, random_point_on_grid,
)

# Fog over X-T, from the start until 20 minutes after DEPART. The direct route
# reaches it about 4.5 minutes after leaving.
LONG_FOG = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(1200))])
HOUR = DepartureWindow(DEPART, DEPART + timedelta(hours=1))
DIRECT_ONLY = DetourBounds(max_extra_ratio=0.1)  # the detour via A is too long


def context(exposure=LONG_FOG, graph=None, policy=CAR, departure=DEPART):
    return SearchContext(graph or fork_graph(), policy, FREE, exposure, departure, FORK_ORIGIN, FORK_DESTINATION)


def opts(**kw):
    kw.setdefault("time_resolution_s", 0.0)
    kw.setdefault("coarse_step_s", 600.0)
    kw.setdefault("refine_step_s", 60.0)
    return DepartureOptions(**kw)


def check_option(option, exposure=LONG_FOG, policy=CAR):
    """The option replays independently to the same metrics, valid."""
    graph = fork_graph()
    replay = evaluate_route(graph, option.path, option.departure, FREE, exposure, policy=policy)
    assert replay.problems == ()
    assert replay.arrival == option.evaluation.arrival
    assert replay.metrics.exposure == pytest.approx(option.evaluation.metrics.exposure)
    assert option.evaluation.metrics.wait_s == option.wait_s
    assert option.departure == DEPART + timedelta(seconds=option.wait_s)


def test_leaving_later_reduces_exposure():
    result = optimise_departure(context(), HOUR, opts(detour=DIRECT_ONLY, wait_weight=0.1))
    assert result.status == "ok"
    best, now = result.best, result.leave_now
    assert now.evaluation.metrics.exposure > 0
    assert best.wait_s > 0 and best.evaluation.metrics.exposure == 0
    assert best.value < now.value
    # Fog ends at 20 min; leaving much later than needed only adds waiting.
    assert best.departure <= at(1200)
    check_option(best)
    check_option(now)
    # Refinement looked between coarse grid points.
    assert any(o.wait_s % 600 for o in result.options)


def test_waiting_not_worth_it():
    # Same fog, but waiting is priced like driving and the fog is light.
    light = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 0.05, None, at(1200))])
    result = optimise_departure(context(light), HOUR,
                                opts(detour=DIRECT_ONLY, wait_weight=1.0, exposure_ref=100.0))
    assert result.status == "ok"
    assert result.best.wait_s == 0
    assert result.best.evaluation.metrics.exposure > 0
    assert result.stats.pruned > 0  # long waits were ruled out by the bound, not searched


def test_detour_beats_waiting_when_waiting_is_expensive():
    # Short fog (until 330 s): the detour misses it at once; waiting ~70 s also
    # would, but here a waiting second costs three driving seconds.
    result = optimise_departure(context(FOG), HOUR, opts(wait_weight=3.0))
    assert result.status == "ok"
    best = result.best
    assert best.evaluation.metrics.exposure == 0
    assert best.wait_s == 0 and IDS["A"] in [e.u for e in best.path.edges]


def test_forecast_horizon_limits_departures():
    horizon = (DEPART, DEPART + timedelta(minutes=30))
    fog = SyntheticFogExposure(LONG_FOG.zones, horizon=horizon)
    result = optimise_departure(context(fog), HOUR, opts(detour=DIRECT_ONLY, wait_weight=0.1))
    assert result.status == "ok"
    assert result.stats.outside_coverage > 0
    assert all(o.status == "outside_coverage" for o in result.options
               if o.departure + timedelta(seconds=200) > horizon[1])
    for o in result.options:
        if o.evaluation is not None:
            assert o.evaluation.arrival <= horizon[1]
            assert o.evaluation.metrics.exposure is not None
    assert result.best.evaluation.arrival <= horizon[1]


def test_window_outside_coverage_recommends_nothing():
    fog = SyntheticFogExposure(LONG_FOG.zones, horizon=(DEPART - timedelta(hours=3), DEPART - timedelta(hours=2)))
    result = optimise_departure(context(fog), HOUR, opts())
    assert result.status == "no_feasible_departure" and result.best is None
    assert result.stats.outside_coverage == len(result.options) > 0


def test_arrival_deadline():
    # A deadline 10 minutes out rules out waiting past the fog.
    window = DepartureWindow(DEPART, DEPART + timedelta(hours=1), arrival_deadline=DEPART + timedelta(minutes=10))
    result = optimise_departure(context(), window, opts(detour=DIRECT_ONLY, wait_weight=0.1))
    assert result.status == "ok"
    assert result.best.evaluation.arrival <= window.arrival_deadline
    assert result.stats.deadline > 0
    assert result.best.evaluation.metrics.exposure > 0
    impossible = DepartureWindow(DEPART, DEPART + timedelta(hours=1), arrival_deadline=DEPART + timedelta(seconds=30))
    result = optimise_departure(context(), impossible, opts())
    assert result.status == "no_feasible_departure"


def test_time_invariant_inputs_leave_at_once():
    result = optimise_departure(context(ClearExposure()), HOUR, opts())
    assert result.status == "ok" and result.best.wait_s == 0
    assert result.stats.searches == 2  # baseline plus one search; nothing else can win
    assert any("nothing depends on the departure time" in w for w in result.warnings)


def test_frontier_is_nondominated_and_includes_extremes():
    result = optimise_departure(context(), HOUR, opts(detour=DIRECT_ONLY, wait_weight=0.1))
    vecs = [(o.evaluation.metrics.total_s, o.evaluation.metrics.exposure, o.evaluation.metrics.length_m)
            for o in result.frontier]
    for a in vecs:
        assert not any(all(x <= y for x, y in zip(b, a)) and b != a for b in vecs)
    # The quickest arrival (leave now) and a fog-free option are both on it.
    assert any(o.wait_s == 0 for o in result.frontier)
    assert any(o.evaluation.metrics.exposure == 0 for o in result.frontier)


def test_budget_truncation_is_reported():
    result = optimise_departure(context(), HOUR, opts(detour=DIRECT_ONLY, wait_weight=0.1, max_searches=1))
    assert result.stats.truncated
    assert any("budget" in w for w in result.warnings)
    assert result.stats.searches <= 2


def test_timed_closure_respected_at_departure():
    # The direct road X-T is closed for the first 15 minutes of the window.
    closure = Closure(edge_ids=frozenset({e for e in fork_graph().edges if {e.u, e.v} == {IDS["X"], IDS["T"]}}),
                      start=DEPART - timedelta(hours=1), end=at(900))
    policy = FeasibilityPolicy(closures=[closure])
    result = optimise_departure(context(ClearExposure(), policy=policy),
                                DepartureWindow(DEPART, DEPART + timedelta(minutes=30)),
                                opts(wait_weight=1.0))
    assert result.status == "no_route" or result.best.wait_s >= 900 - 400
    for o in result.options:
        if o.path is not None:
            replay = evaluate_route(fork_graph(), o.path, o.departure, FREE, ClearExposure(), policy=policy)
            assert replay.problems == ()


def test_context_for_departure_shares_bounds():
    base = context()
    later = base.for_departure(at(600))
    assert later.start == at(600)
    base.lower_bounds(base.destination_tiers[0])
    later.lower_bounds(later.destination_tiers[0])
    assert base.stats.bound_searches == 2 and later.stats.bound_searches == 0
    assert later._exposure is not base._exposure


def test_wait_weight_in_objective():
    result = optimise_departure(context(), HOUR, opts(detour=DIRECT_ONLY, wait_weight=0.1))
    best = result.best
    again = objective(best.evaluation.metrics, ObjectiveWeights(time=1, exposure=1), result.scales, wait_weight=0.1)
    assert again.value == pytest.approx(best.value)


def test_invalid_inputs():
    with pytest.raises(ValueError):
        DepartureWindow(DEPART, DEPART - timedelta(minutes=1))
    with pytest.raises(ValueError):
        DepartureWindow(DEPART.replace(tzinfo=None), DEPART.replace(tzinfo=None))
    with pytest.raises(ValueError):
        DepartureOptions(coarse_step_s=60, refine_step_s=120)
    with pytest.raises(ValueError):
        optimise_departure(context(), DepartureWindow(at(60), at(120)), opts())
    with pytest.raises(ValueError):
        optimise_departure(context(), DepartureWindow(DEPART, DEPART + timedelta(days=3)), opts(coarse_step_s=60))


def _oracle(ctx, weights, scales, wait, cap, wait_weight):
    """Exact optimum of J (wait included) for one departure, or inf."""
    c = ctx.for_departure(DEPART + timedelta(seconds=wait))
    r = search_route(c, weights, scales, time_resolution_s=0, max_duration_s=cap)
    if r.path.status != "ok":
        return math.inf
    ev = evaluate_route(c.graph, r.path, c.start, FREE, c.exposure, policy=c.policy)
    m = ev.metrics.__class__(ev.metrics.drive_s, ev.metrics.length_m, ev.metrics.exposure,
                             ev.metrics.exposure_status, wait)
    score = objective(m, weights, scales, wait_weight=wait_weight)
    return score.value if score.rankable else math.inf


@pytest.mark.parametrize("seed", range(25))
def test_random_instances_against_departure_oracle(seed):
    """Never worse than the exact optimum at any coarse grid departure, and
    never better than the exact optimum at its own departure."""
    rng = random.Random(900 + seed)
    graph = random_graph(seed, size=4 + seed % 2)
    o_point, d_point = random_point_on_grid(rng), random_point_on_grid(rng)
    fog = random_fog(rng, 1500)
    ctx = SearchContext(graph, CAR, FREE, fog, DEPART, o_point, d_point, max_snap_m=600)
    if not ctx.origin_tiers or not ctx.destination_tiers:
        pytest.skip("no snap")
    weights = rng.choice([ObjectiveWeights(time=1, exposure=1), ObjectiveWeights(time=1, distance=0.3, exposure=3)])
    o = DepartureOptions(weights=weights, wait_weight=rng.choice([0.1, 0.5, 1.0]), time_resolution_s=0,
                         coarse_step_s=300, refine_step_s=75, max_searches=50)
    window = DepartureWindow(DEPART, DEPART + timedelta(minutes=20))
    result = optimise_departure(ctx, window, o)
    if result.status != "ok":
        assert result.status in ("no_route", "origin_snap_failed", "destination_snap_failed")
        return
    assert not result.stats.truncated
    best = result.best
    grid = [i * 300.0 for i in range(5)]
    oracle = {w: _oracle(ctx, weights, result.scales, w, result.drive_limit_s, o.wait_weight) for w in grid}
    assert best.value <= min(oracle.values()) + 1e-9
    own = _oracle(ctx, weights, result.scales, best.wait_s, result.drive_limit_s, o.wait_weight)
    assert best.value >= own - 1e-9
    replay = evaluate_route(graph, best.path, best.departure, FREE, fog, policy=CAR)
    assert replay.problems == () and replay.metrics.drive_s <= result.drive_limit_s + 1e-6
