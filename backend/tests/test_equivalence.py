"""Performance work must not change results: optimised paths versus plain references."""

import math

import pytest
import random
from datetime import timedelta

from pathfinding.forecast import FogZone, SyntheticFogExposure
from pathfinding.geo import edge_profile, haversine_m, point_at
from pathfinding.schemas import Coordinate
from test_static_search import random_graph
from test_time_dependent import DEPART, at


def naive_synthetic(ev: SyntheticFogExposure, edge, entry, exit_, a=0.0, b=1.0):
    """The evaluator's arithmetic with no caching or culling."""
    if ev.horizon and (entry < ev.horizon[0] or exit_ > ev.horizon[1]):
        return None, "outside_horizon"
    profile = edge_profile(edge.geometry)
    samples = max(1, math.ceil((b - a) * edge.length_m / ev.spacing_m))
    duration = (exit_ - entry).total_seconds()
    total = 0.0
    for i in range(samples):
        share = (i + 0.5) / samples
        point = point_at(edge.geometry, profile, a + share * (b - a))
        if any(haversine_m(point, c) <= r for c, r in ev.gaps):
            return None, "unavailable"
        moment = entry + (exit_ - entry) * share
        total += sum(z.intensity_at(point, moment) for z in ev.zones) * duration / samples
    return total, "ok"


def test_synthetic_exposure_culling_is_exact():
    rng = random.Random(42)
    for seed in range(6):
        graph = random_graph(seed, size=8)
        zones = [FogZone(Coordinate(28 + rng.uniform(0, 0.035), 77 + rng.uniform(0, 0.035)), rng.uniform(50, 900),
                         rng.uniform(0.1, 3), rng.choice([None, at(rng.uniform(0, 300))]),
                         rng.choice([None, at(rng.uniform(300, 900))])) for _ in range(rng.randint(0, 5))]
        gaps = [(Coordinate(28 + rng.uniform(0, 0.035), 77 + rng.uniform(0, 0.035)), rng.uniform(50, 400))
                for _ in range(rng.randint(0, 2))]
        ev = SyntheticFogExposure(zones, gaps=gaps, spacing_m=rng.choice([30.0, 100.0, 400.0]))
        for edge in graph.edges.values():
            for _ in range(3):
                a = rng.choice([0.0, rng.uniform(0, 0.5)])
                b = rng.choice([1.0, rng.uniform(0.5, 1)])
                entry = at(rng.uniform(0, 900))
                exit_ = entry + timedelta(seconds=rng.uniform(1, 120))
                got = ev.evaluate(edge, entry, exit_, a, b)
                assert (got.cost, got.status) == naive_synthetic(ev, edge, entry, exit_, a, b)


def test_context_duration_matches_provider_exactly():
    from pathfinding.feasibility import FeasibilityPolicy
    from pathfinding.search.context import SearchContext
    from pathfinding.travel_time import FreeFlowTravelTime
    rng = random.Random(7)
    graph = random_graph(11, size=8)
    travel = FreeFlowTravelTime()
    ctx = SearchContext(graph, FeasibilityPolicy(), travel, SyntheticFogExposure(), DEPART,
                        Coordinate(28.0, 77.0), Coordinate(28.03, 77.03))
    assert ctx._speeds is not None
    for edge in graph.edges.values():
        for _ in range(3):
            a = rng.choice([0.0, rng.uniform(0, 0.5)])
            b = rng.choice([1.0, rng.uniform(0.5, 1)])
            assert ctx.duration(edge, 0.0, a, b) == travel.traversal_seconds(edge, DEPART, b - a)

    class Slower(FreeFlowTravelTime):
        def traversal_seconds(self, edge, entry_time, fraction=1.0):
            return 2 * super().traversal_seconds(edge, entry_time, fraction)
    ctx = SearchContext(graph, FeasibilityPolicy(), Slower(), SyntheticFogExposure(), DEPART,
                        Coordinate(28.0, 77.0), Coordinate(28.03, 77.03))
    assert ctx._speeds is None  # overridden durations are never bypassed


def test_trapped_origin_tier_is_skipped_without_changing_the_route():
    """A closer road that leads nowhere (a one-way loop) is skipped cheaply."""
    from pathfinding.costs import ObjectiveWeights, ReferenceScales
    from pathfinding.graph import RoadGraph
    from pathfinding.schemas import EdgeId, RoadEdge, RoadNode
    from pathfinding.search.context import SearchContext
    from pathfinding.search.time_dependent import search_route
    from test_time_dependent import CAR, FOG, FORK_DESTINATION, FORK_ORIGIN, FREE, fork_graph
    base = fork_graph()
    # Two one-way edges forming a closed loop just north of the origin road.
    a, b = Coordinate(28.0004, 76.9970), Coordinate(28.0004, 76.9980)
    loop = [RoadEdge(EdgeId(901, 902, 0), haversine_m(a, b), (a, b), "service", (901,), {"oneway": "yes"}),
            RoadEdge(EdgeId(902, 901, 0), haversine_m(a, b), (b, a), "service", (902,), {"oneway": "yes"})]
    graph = RoadGraph(list(base.nodes.values()) + [RoadNode(901, *a), RoadNode(902, *b)],
                      list(base.edges.values()) + loop)
    origin = Coordinate(28.0003, 76.9975)  # nearer the loop than the real road
    ctx = SearchContext(graph, CAR, FREE, FOG, DEPART, origin, FORK_DESTINATION, max_snap_m=250)
    assert {s.edge_id.u for s in ctx.origin_tiers[0]} <= {901, 902}
    assert ctx.trapped(0, 0)
    r = search_route(ctx, ObjectiveWeights(time=1, exposure=1), ReferenceScales(400, 2000, 10), time_resolution_s=0)
    plain = SearchContext(graph, CAR, FREE, FOG, DEPART, origin, FORK_DESTINATION, max_snap_m=250)
    plain.trapped = lambda i, j: False
    q = search_route(plain, ObjectiveWeights(time=1, exposure=1), ReferenceScales(400, 2000, 10),
                     time_resolution_s=0)
    assert r.path.status == q.path.status == "ok"
    assert (r.path.edges, r.cost, r.arrival) == (q.path.edges, q.cost, q.arrival)
    assert not ctx.trapped(1, 0)


def test_penalty_aware_bound_keeps_penalised_optimum():
    """Exact penalised searches: the tighter bound finds the same optimum as a zero bound."""
    from pathfinding.costs import ObjectiveWeights, ReferenceScales
    from pathfinding.feasibility import FeasibilityPolicy
    from pathfinding.search.context import SearchContext
    from pathfinding.search.time_dependent import search_route
    from test_time_dependent import FREE, random_fog, random_point_on_grid
    rng = random.Random(11)
    checked = 0
    for seed in range(15):
        graph = random_graph(200 + seed, size=6)
        fog = random_fog(rng, 1200)
        o, d = random_point_on_grid(rng), random_point_on_grid(rng)
        factors = {e: rng.choice([1.0, 1.5, 3.0]) for e in graph.edges if rng.random() < 0.5}
        w = rng.choice([ObjectiveWeights(time=1, exposure=1), ObjectiveWeights(time=1, distance=0.5, exposure=2)])
        sc = ReferenceScales(300, 2000, 50)
        tight = SearchContext(graph, FeasibilityPolicy(), FREE, fog, DEPART, o, d, max_snap_m=600)
        zero = SearchContext(graph, FeasibilityPolicy(), FREE, fog, DEPART, o, d, max_snap_m=600)
        zero.weighted_bound = lambda dest, wt, wd, f, *rest, z=zero: {n: 0.0 for n in z.lower_bounds(dest)[0]}
        a = search_route(tight, w, sc, max_duration_s=2500, time_resolution_s=0, edge_factors=factors)
        b = search_route(zero, w, sc, max_duration_s=2500, time_resolution_s=0, edge_factors=factors)
        assert a.path.status == b.path.status
        if a.path.status == "ok":
            checked += 1
            assert a.cost == pytest.approx(b.cost, rel=1e-12, abs=1e-12)
            assert a.stats.expanded <= b.stats.expanded
    assert checked >= 8


def test_balanced_shortcut_matches_lowest_exposure_search():
    """Exact searches: whenever the shortcut fires, a real lowest-exposure
    search finds no route with smaller J_low."""
    from pathfinding.alternatives import TIE_BREAK, Preferences, generate_alternatives
    from pathfinding.costs import ObjectiveWeights, objective
    from pathfinding.feasibility import FeasibilityPolicy
    from pathfinding.search.context import SearchContext
    from pathfinding.search.time_dependent import search_route
    from test_time_dependent import FREE, random_fog, random_point_on_grid
    rng = random.Random(21)
    fired = 0
    low_w = ObjectiveWeights(time=TIE_BREAK, exposure=1.0)
    for seed in range(40):
        graph = random_graph(300 + seed, size=6)
        fog = random_fog(rng, 900)
        o, d = random_point_on_grid(rng), random_point_on_grid(rng)
        ctx = SearchContext(graph, FeasibilityPolicy(), FREE, fog, DEPART, o, d, max_snap_m=600)
        result = generate_alternatives(ctx, Preferences(time_resolution_s=0, extra_alternatives=0))
        if result.status != "ok" or result.timings.get("lowest_exposure_s") != 0.0:
            continue
        fired += 1
        low = next(c for c in result.candidates if "lowest_exposure" in c.roles)
        fresh = SearchContext(graph, FeasibilityPolicy(), FREE, fog, DEPART, o, d, max_snap_m=600)
        direct = search_route(fresh, low_w, result.scales, time_resolution_s=0, max_duration_s=result.horizon_s)
        assert direct.path.status == "ok"
        mine = objective(low.metrics, low_w, result.scales).value
        assert mine == pytest.approx(direct.cost, rel=1e-9, abs=1e-12)
    assert fired >= 3
