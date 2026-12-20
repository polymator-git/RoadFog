"""Moving fog on small road networks where the right answer is known.

Every case is deterministic and uses no weather model: ``Fog`` states the
visibility at any place and minute. Single answers are checked against
``exhaustive_time_dependent``, which tries every route. Families of random
cases come in two sets: one the engine was tuned on, and one held out.

The base network is a fork. North is the fast road, south the slow one::

    0 -- 1 == north (9 km, 90 km/h) == 2 -- 3        all roads run west to east
           == south (10 km, 60 km/h) ==
"""

import math
import random
from datetime import timedelta

import pytest

from pathfinding.alternatives import Preferences, generate_alternatives, overlap
from pathfinding.costs import DetourBounds, ObjectiveWeights, ReferenceScales
from pathfinding.departure import DepartureOptions, DepartureWindow, optimise_departure
from pathfinding.environment import visibility_fog_seconds
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import FogPrediction
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from pathfinding.prediction import PredictionExposureEvaluator
from pathfinding.schemas import Closure, Coordinate, EdgeId, RoadEdge, RoadNode, TurnRestriction, VehicleProfile
from pathfinding.search.context import SearchContext
from pathfinding.search.reference import exhaustive_time_dependent
from pathfinding.search.time_dependent import search_route
from pathfinding.speed import VisibilitySpeedModel
from pathfinding.travel_time import FreeFlowTravelTime, VisibilityTravelTime
from test_static_search import random_graph
from test_time_dependent import CAR, DEPART, FREE

LAT, LON = 28.0, 77.0
KM = 0.01  # degrees of longitude, roughly a kilometre here
UNIT = ReferenceScales(1.0, 1.0, 1.0)
NORTH, SOUTH = LAT + 0.02, LAT - 0.02
CLEAR, DENSE, HAZE = 20_000.0, 150.0, 4_000.0
BALANCED = ObjectiveWeights(time=1.0, exposure=2.0)
LEAST_FOG = ObjectiveWeights(time=0.001, exposure=1.0)


class Fog:
    """``visibility(lat, lon, minute)`` in metres; ``None`` is unknown."""

    source = "scenario"

    def __init__(self, visibility):
        self.visibility = visibility

    def prefetch(self, points, start, end):
        pass

    def predict_batch(self, queries):
        out = []
        for q in queries:
            v = self.visibility(q.lat, q.lon, (q.time - DEPART).total_seconds() / 60)
            out.append(FogPrediction(q.time, self.source, visibility_m=v, status="ok" if v is not None else "unavailable"))
        return out


def network(roads, restrictions=()):
    """``roads``: ``(u, v, points, maxspeed, tags)`` one way each; way ids count from 1."""
    nodes, edges, keys = {}, [], {}
    for way, (u, v, points, speed, tags) in enumerate(roads, 1):
        line = tuple(Coordinate(*p) for p in points)
        nodes[u], nodes[v] = RoadNode(u, *line[0]), RoadNode(v, *line[-1])
        key = keys[u, v] = keys.get((u, v), -1) + 1
        length = sum(haversine_m(a, b) for a, b in zip(line, line[1:]))
        edges.append(RoadEdge(EdgeId(u, v, key), length, line, "primary", (way,), {"maxspeed": str(speed), **tags}))
    return RoadGraph(nodes.values(), edges, restrictions)


def fork(north_tags=None, south_tags=None, pieces=3):
    a, b = (LAT, LON + KM), (LAT, LON + 10 * KM)
    roads = [(0, 1, [(LAT, LON), a], 60, {}), (2, 3, [b, (LAT, LON + 11 * KM)], 60, {})]
    for side, (lat, speed, tags) in enumerate(((NORTH, 90, north_tags), (SOUTH, 60, south_tags))):
        line = [a] + [(lat, LON + (1 + 9 * k / pieces) * KM) for k in range(1, pieces)] + [b]
        ids = [1] + [10 * (side + 1) + k for k in range(1, pieces)] + [2]
        roads += [(ids[k], ids[k + 1], [line[k], line[k + 1]], speed, tags or {}) for k in range(pieces)]
    return network(roads)


ORIGIN, DESTINATION = Coordinate(LAT, LON + 0.2 * KM), Coordinate(LAT, LON + 10.8 * KM)


def forecast(visibility, graph, hours=3.0, slot_s=60.0, cell_deg=0.005):
    field = PredictionExposureEvaluator(Fog(visibility), exposure_of=visibility_fog_seconds, units="fog-seconds",
                                        cell_deg=cell_deg, slot_s=slot_s, spacing_m=250, linear=True)
    field.prepare(graph, DEPART, DEPART + timedelta(hours=hours))
    return field


def context_of(graph, visibility, *, policy=CAR, slowed=False, depart=DEPART, origin=ORIGIN, destination=DESTINATION,
               **lattice):
    field = forecast(visibility, graph, **lattice)
    travel = VisibilityTravelTime(FREE, field, spacing_m=250) if slowed else FREE
    return SearchContext(graph, policy, travel, field, depart, origin, destination, max_snap_m=600)


def best_route(graph, visibility, weights, *, horizon=3600.0, **options):
    """The engine's exact answer, confirmed by trying every route."""
    ctx = context_of(graph, visibility, **options)
    found = search_route(ctx, weights, UNIT, time_resolution_s=0, max_duration_s=horizon)
    truth = exhaustive_time_dependent(graph, ctx.policy, ctx.origin_tiers[0], ctx.destination_tiers[0], ctx.start,
                                      ctx.travel_time, ctx.exposure, weights, UNIT, max_duration_s=horizon)
    if truth is None:
        assert found.path.status != "ok"
        return None
    assert found.path.status == "ok" and found.cost == pytest.approx(truth[0], rel=1e-9)
    replay = evaluate_route(graph, found.path, ctx.start, ctx.travel_time, ctx.exposure, policy=ctx.policy)
    assert replay.valid and replay.arrival == found.arrival
    return replay


def side(route):
    nodes = {t.edge_id.v for t in route.traversals}
    return "north" if nodes & set(range(10, 20)) else "south"


def on_north(lat):
    return lat > LAT + 0.012


# --- the twelve cases ---

def test_fog_forms_before_the_vehicle_arrives():
    """1. The fast road is clear at departure and foggy by the time it is reached."""
    route = best_route(fork(), lambda lat, lon, m: DENSE if on_north(lat) and m >= 2 else CLEAR, BALANCED)
    assert side(route) == "south" and route.metrics.exposure == 0


def test_fog_clears_before_the_vehicle_arrives():
    """2. The mirror image: foggy at departure, clear on arrival. No reason to avoid it."""
    route = best_route(fork(), lambda lat, lon, m: DENSE if on_north(lat) and m < 2 else CLEAR, BALANCED)
    assert side(route) == "north" and route.metrics.exposure == 0


@pytest.mark.parametrize("first, choice", [("north", "north"), ("south", "south")])
def test_fog_moves_from_one_corridor_to_the_other(first, choice):
    """3. One bank starts on ``first`` and crosses over after two minutes, before either road is reached."""
    def visibility(lat, lon, m):
        foggy_north = (first == "north") == (m < 2)
        return DENSE if abs(lat - LAT) > 0.012 and on_north(lat) == foggy_north else CLEAR
    route = best_route(fork(), visibility, BALANCED)
    assert side(route) == choice and route.metrics.exposure == 0


@pytest.mark.parametrize("haze_m, choice", [(8_000.0, "south"), (1_000.0, "north")])
def test_short_dense_fog_against_long_haze(haze_m, choice):
    """4. A short dense bank to the north, haze all along the south: the total decides, not the worst spot."""
    def visibility(lat, lon, m):
        if on_north(lat):
            return DENSE if LON + 5 * KM <= lon <= LON + 6.5 * KM else CLEAR
        return haze_m if lat < LAT - 0.012 else CLEAR
    assert side(best_route(fork(), visibility, LEAST_FOG)) == choice


@pytest.mark.parametrize("exposure_weight, choice", [(5.0, "south"), (0.1, "north")])
def test_fast_route_through_fog_or_slower_one_around(exposure_weight, choice):
    """5. The preference decides, and either way the fog on the fast road is counted."""
    route = best_route(fork(), lambda lat, lon, m: DENSE if on_north(lat) else CLEAR,
                       ObjectiveWeights(time=1.0, exposure=exposure_weight))
    assert side(route) == choice and (route.metrics.exposure > 0) == (choice == "north")


def test_a_later_departure_avoids_the_fog():
    """6. Both roads are foggy for twenty minutes; the best departure matches trying every one."""
    graph = fork()

    def visibility(lat, lon, m):
        return DENSE if abs(lat - LAT) > 0.012 and m < 20 else CLEAR
    ctx = context_of(graph, visibility)
    window = DepartureWindow(DEPART, DEPART + timedelta(minutes=40))
    weights = ObjectiveWeights(time=1.0, exposure=3.0)
    result = optimise_departure(ctx, window, DepartureOptions(
        weights=weights, wait_weight=0.3, coarse_step_s=600, refine_step_s=300, max_searches=20, time_resolution_s=0,
        detour=DetourBounds(max_extra_ratio=1.0)))
    assert result.best.wait_s > 0 and result.leave_now.evaluation.metrics.exposure > 0
    assert result.best.evaluation.metrics.exposure < 0.2 * result.leave_now.evaluation.metrics.exposure
    for minutes in range(0, 45, 5):  # every departure on the refined grid
        at = ctx.for_departure(DEPART + timedelta(minutes=minutes))
        truth = exhaustive_time_dependent(graph, CAR, at.origin_tiers[0], at.destination_tiers[0], at.start, FREE,
                                          at.exposure, weights, result.scales, max_duration_s=result.drive_limit_s)
        if minutes * 60 in {o.wait_s for o in result.options}:
            waited = 0.3 * minutes * 60 / result.scales.time_s
            assert result.best.value <= 1.01 * (truth[0] + waited) + 1e-9


def test_fog_on_every_route_is_reported_not_hidden():
    """7. No clear option: the thinner fog wins and nothing claims zero exposure."""
    ctx = context_of(fork(), lambda lat, lon, m: 300.0 if on_north(lat) else 900.0, slowed=True)
    result = generate_alternatives(ctx, Preferences(weights=BALANCED, time_resolution_s=0,
                                                    detour=DetourBounds(max_extra_ratio=1.0)))
    assert result.status == "ok" and all(c.metrics.exposure > 0 for c in result.candidates)
    least = next(c for c in result.candidates if "lowest_exposure" in c.roles)
    assert least.metrics.exposure == min(c.metrics.exposure for c in result.candidates)


def test_a_missing_forecast_is_neither_clear_nor_chosen():
    """8. The fast road has no forecast. It is not scored as clear, and with no forecast at all nothing ranks."""
    graph = fork()
    partly = context_of(graph, lambda lat, lon, m: None if on_north(lat) else HAZE)
    result = generate_alternatives(partly, Preferences(weights=BALANCED, time_resolution_s=0,
                                                       detour=DetourBounds(max_extra_ratio=1.0)))
    fastest = next(c for c in result.candidates if "fastest" in c.roles)
    balanced = next(c for c in result.candidates if "balanced" in c.roles)
    assert fastest.metrics.exposure is None and not fastest.objective.rankable
    assert side(balanced.evaluation) == "south" and balanced.metrics.exposure > 0
    blind = generate_alternatives(context_of(graph, lambda lat, lon, m: None),
                                  Preferences(weights=BALANCED, detour=DetourBounds(max_extra_ratio=1.0)))
    assert not any(c.objective.rankable for c in blind.candidates)


def test_a_timed_closure_while_fog_moves():
    """9. The clear road closes before it is reached; the foggy one is all that is left. Later it reopens."""
    def closed(until):
        return FeasibilityPolicy(closures=(Closure(edge_ids=frozenset({EdgeId(1, 21, 0)}),
                                                   start=DEPART + timedelta(minutes=0.5),
                                                   end=DEPART + timedelta(minutes=until)),))

    def visibility(lat, lon, m):
        return DENSE if on_north(lat) else CLEAR
    assert side(best_route(fork(), visibility, BALANCED)) == "south"
    shut = best_route(fork(), visibility, BALANCED, policy=closed(30))
    assert side(shut) == "north" and shut.metrics.exposure > 0
    assert side(best_route(fork(), visibility, BALANCED, policy=closed(0.6))) == "south"


def test_visibility_changes_while_on_a_long_road():
    """10. Fog reaches a 20 km road four minutes into driving it: the rest is slower and counted, the start is not."""
    line = [(LAT, LON), (LAT, LON + 20 * KM)]
    graph = network([(0, 1, line, 60, {}), (1, 2, [line[1], (LAT, LON + 21 * KM)], 60, {})])
    field = forecast(lambda lat, lon, m: DENSE if m >= 4 else CLEAR, graph)
    travel = VisibilityTravelTime(FREE, field, VisibilitySpeedModel(), spacing_m=250, risk_basis="time")
    edge = graph.edges[EdgeId(0, 1, 0)]
    speed, slow = FREE.speed_kph(edge)[0] / 3.6, travel.speed_model.factor(DENSE)
    seconds = travel.traversal_seconds(edge, DEPART)
    assert 0 < slow < 1 and seconds == pytest.approx(240 + (edge.length_m - 240 * speed) / (speed * slow), rel=1e-6)
    cost = field.evaluate(edge, DEPART, DEPART + timedelta(seconds=seconds)).cost
    assert cost == pytest.approx(seconds - 240, rel=0.02)  # the index is 1 below 200 m


def test_the_shorter_road_is_too_low_for_the_vehicle():
    """11. A bridge on the fast road: a lorry takes the other one, fog or not, and a car does not."""
    graph = fork(north_tags={"maxheight": "3.5"})
    lorry = FeasibilityPolicy(VehicleProfile(mode="hgv", height_m=4.0))

    def visibility(lat, lon, m):
        return CLEAR if on_north(lat) else 800.0
    route = best_route(graph, visibility, BALANCED, policy=lorry)
    assert side(route) == "south" and route.metrics.exposure > 0
    assert side(best_route(graph, visibility, BALANCED)) == "north"
    result = generate_alternatives(context_of(graph, visibility, policy=lorry), Preferences(weights=BALANCED))
    assert {side(c.evaluation) for c in result.candidates} == {"south"}


def test_a_better_balanced_route_is_offered_however_similar():
    """A short bypass round a dense bank shares most of the fast road, and is still the answer.
    A long way round in clear air has the least fog, so only its score keeps the bypass."""
    line = [(LAT, LON + k * 10 * KM) for k in range(5)]
    roads = [(k, k + 1, [line[k], line[k + 1]], 60, {}) for k in range(4)]
    roads.append((2, 3, [line[2], (LAT + 0.03, LON + 25 * KM), line[3]], 60, {}))
    roads.append((1, 3, [line[1], (LAT + 0.17, LON + 20 * KM), line[3]], 60, {}))

    def visibility(lat, lon, m):
        if abs(lat - LAT) < 0.004 and LON + 22 * KM < lon < LON + 28 * KM:
            return DENSE
        return 3_000.0 if lat < LAT + 0.04 else CLEAR
    ctx = context_of(network(roads), visibility, origin=Coordinate(LAT, LON + KM),
                     destination=Coordinate(LAT, LON + 39 * KM))
    result = generate_alternatives(ctx, Preferences(weights=BALANCED, time_resolution_s=0, max_overlap=0.6,
                                                    detour=DetourBounds(max_extra_ratio=2.0)))
    best = min(result.candidates, key=lambda c: c.objective.value)
    assert best.roles == ("balanced",)
    fastest = next(c for c in result.candidates if "fastest" in c.roles)
    assert overlap(best.evaluation, fastest.evaluation) > 0.6


def test_parallel_roads_and_a_forbidden_turn():
    """12. Two roads join the same junctions, and the clear one may not be entered from the approach."""
    a, b = (LAT, LON + KM), (LAT, LON + 6 * KM)
    roads = [(0, 1, [(LAT, LON), a], 60, {}),
             (1, 2, [a, b], 60, {}),                                                     # way 2: straight, foggy
             (1, 2, [a, (NORTH, LON + 3.5 * KM), b], 60, {}),                            # way 3: round, clear
             (2, 3, [b, (LAT, LON + 11 * KM)], 60, {})]

    def visibility(lat, lon, m):
        return DENSE if abs(lat - LAT) < 0.004 and LON + 2 * KM < lon < LON + 5 * KM else CLEAR
    free = best_route(network(roads), visibility, BALANCED)
    assert [t.edge_id for t in free.traversals][1] == EdgeId(1, 2, 1)
    no_entry = TurnRestriction("no", 1, 1, 3, "left_turn", frozenset(), None)
    turned = best_route(network(roads, [no_entry]), visibility, BALANCED)
    assert [t.edge_id for t in turned.traversals][1] == EdgeId(1, 2, 0) and turned.metrics.exposure > 0


# --- families of random cases ---

def drifting(seed):
    """Several banks, each drifting across the network, forming and clearing."""
    rng = random.Random(seed)
    banks = [(28 + rng.uniform(0, 0.02), 77 + rng.uniform(0, 0.02), rng.uniform(-0.002, 0.002),
              rng.uniform(-0.002, 0.002), rng.uniform(0.003, 0.008), rng.uniform(0, 4), rng.uniform(3, 20),
              10 ** rng.uniform(2, 3.7)) for _ in range(4)]

    def visibility(lat, lon, m):
        seen = [v for y, x, dy, dx, size, begins, lasts, v in banks
                if begins <= m < begins + lasts and math.hypot(lat - y - dy * m, lon - x - dx * m) < size]
        return min(seen, default=CLEAR)
    return visibility


TUNED, HELD_OUT = range(10), range(1000, 1014)


@pytest.mark.parametrize("slowed", [False, True])
@pytest.mark.parametrize("seed", [*TUNED, *HELD_OUT])
def test_drifting_fog_matches_trying_every_route(seed, slowed):
    graph, rng = random_graph(seed, size=4), random.Random(seed)
    ends = [Coordinate(28 + rng.uniform(0, 0.015), 77 + rng.uniform(0, 0.015)) for _ in range(2)]
    ctx = context_of(graph, drifting(seed), slowed=slowed, origin=ends[0], destination=ends[1])
    if not ctx.origin_tiers or not ctx.destination_tiers:
        pytest.skip("no road near an endpoint")
    fastest = search_route(ctx, ObjectiveWeights(time=1.0), UNIT)
    if fastest.path.status != "ok" or fastest.path.origin not in ctx.origin_tiers[0] \
            or fastest.path.destination not in ctx.destination_tiers[0]:
        pytest.skip("not connected between the nearest roads")
    horizon = 1.5 * (fastest.arrival - DEPART).total_seconds() + 30
    for weights, tolerance in ((BALANCED, 0.0), (LEAST_FOG, 0.0), (BALANCED, 0.01), (LEAST_FOG, 0.05)):
        found = search_route(ctx, weights, UNIT, time_resolution_s=0, max_duration_s=horizon, tolerance=tolerance)
        truth, _ = exhaustive_time_dependent(graph, CAR, ctx.origin_tiers[0], ctx.destination_tiers[0], DEPART,
                                             ctx.travel_time, ctx.exposure, weights, UNIT, max_duration_s=horizon)
        assert truth * (1 - 1e-9) - 1e-9 <= found.cost <= truth * (1 + tolerance) * (1 + 1e-9) + 1e-9
        assert evaluate_route(graph, found.path, DEPART, ctx.travel_time, ctx.exposure, policy=CAR).valid


@pytest.mark.parametrize("seed", [*range(4), *range(2000, 2006)])
def test_reported_gaps_hold_on_larger_networks(seed):
    """Whatever cut a search short, the best route is no better than the reported gap allows."""
    graph = random_graph(seed, size=9)
    far = Coordinate(28.038, 77.038)
    ctx = context_of(graph, drifting(seed), slowed=True, origin=Coordinate(28.002, 77.002), destination=far)
    fastest = search_route(ctx, ObjectiveWeights(time=1.0), UNIT)
    if fastest.path.status != "ok":
        pytest.skip("not connected")
    options = dict(time_resolution_s=0, max_duration_s=1.4 * (fastest.arrival - DEPART).total_seconds())
    exact = search_route(ctx, BALANCED, UNIT, **options)
    assert exact.stats.exact
    capped = search_route(ctx, BALANCED, UNIT, max_labels=40, **options)
    assert capped.path.status == "ok" and exact.cost <= capped.cost * (1 + 1e-9)
    assert capped.stats.gap is not None and capped.cost <= exact.cost * (1 + capped.stats.gap) * (1 + 1e-9)


def cut(graph, pieces):
    """The same network with every road cut into equal ``pieces`` (same way ids, so turn rules still hold)."""
    nodes, edges, fresh, inner = dict(graph.nodes), [], max(graph.nodes) + 1, {}
    for e in graph.edges.values():
        a, b = e.geometry[0], e.geometry[-1]
        line = [Coordinate(a.lat + (b.lat - a.lat) * k / pieces, a.lon + (b.lon - a.lon) * k / pieces)
                for k in range(pieces + 1)]
        road = (frozenset((e.id.u, e.id.v)), e.id.key, e.way_ids)
        ids = inner.get(road)
        if ids is None:  # both directions pass the same nodes
            ids = inner[road] = [e.id.u, *range(fresh, fresh + pieces - 1), e.id.v]
            fresh += pieces - 1
        if ids[0] != e.id.u:
            ids = ids[::-1]
        for k in range(pieces):
            nodes.setdefault(ids[k], RoadNode(ids[k], *line[k]))
            edges.append(RoadEdge(EdgeId(ids[k], ids[k + 1], e.id.key), haversine_m(line[k], line[k + 1]),
                                  (line[k], line[k + 1]), e.road_class, e.way_ids, e.tags))
    return RoadGraph(nodes.values(), edges, [r for rs in graph.restrictions_at.values() for r in rs])


COARSE = dict(slot_s=300.0, cell_deg=0.01)  # wide enough for whole chains, as in a real forecast


@pytest.mark.parametrize("seed", [*range(15), *range(3000, 3015)])
def test_driving_a_chain_in_one_step_changes_nothing(seed):
    """Searches may price roads without a junction between them together (``hops``, ``chains``).
    The truth is the exact search without a loaded forecast, which uses neither."""
    graph, rng = cut(random_graph(seed, size=6), 4), random.Random(seed)
    ends = [Coordinate(28 + rng.uniform(0, 0.025), 77 + rng.uniform(0, 0.025)) for _ in range(2)]
    ctx = context_of(graph, drifting(seed), slowed=True, origin=ends[0], destination=ends[1], **COARSE)
    fastest = search_route(ctx, ObjectiveWeights(time=1.0), UNIT)
    if fastest.path.status != "ok":
        pytest.skip("not connected")
    horizon = 1.5 * (fastest.arrival - DEPART).total_seconds() + 30
    for weights in (BALANCED, LEAST_FOG):
        costs = []
        for loaded, resolution in ((False, 0), (True, 0), (True, 1e-3)):  # a millisecond merges nothing that matters
            ctx.results.clear(), ctx.known_paths.clear()
            ctx.exposure.loaded = loaded
            found = search_route(ctx, weights, UNIT, time_resolution_s=resolution, max_duration_s=horizon)
            costs.append(found.cost)
            replay = evaluate_route(graph, found.path, DEPART, ctx.travel_time, ctx.exposure, policy=CAR)
            assert replay.valid and replay.arrival == found.arrival  # reported times are exact either way
        assert costs[1:] == pytest.approx(costs[:1] * 2, rel=1e-6)


def test_chains_are_really_driven_in_one_step():
    ctx = context_of(cut(random_graph(2, size=6), 8), lambda lat, lon, m: 900.0, slowed=True,
                     origin=Coordinate(28.001, 77.001), destination=Coordinate(28.024, 77.024), **COARSE)
    whole, pieces = (search_route(ctx, BALANCED, UNIT, time_resolution_s=r, max_duration_s=3000.0) for r in (1e-3, 0))
    assert whole.cost == pytest.approx(pieces.cost, rel=1e-6)
    assert whole.stats.expanded < 0.6 * pieces.stats.expanded


def test_an_unreachable_nearest_road_is_found_out_once(monkeypatch):
    """The road nearest the origin leads nowhere. Every departure uses the next one, and only the first looks."""
    from pathfinding.search import forecast_bound
    graph = fork()
    stub = [(LAT + 0.0005, LON + 0.1 * KM), (LAT + 0.0005, LON + 0.4 * KM)]
    roads = [RoadEdge(EdgeId(900, 901, 0), haversine_m(*(Coordinate(*p) for p in stub)),
                      tuple(Coordinate(*p) for p in stub), "primary", (99,), {"maxspeed": "60"})]
    graph = RoadGraph([*graph.nodes.values(), RoadNode(900, *stub[0]), RoadNode(901, *stub[1])],
                      [*graph.edges.values(), *roads])
    ctx = context_of(graph, lambda lat, lon, m: HAZE, origin=Coordinate(LAT + 0.0005, LON + 0.2 * KM))
    monkeypatch.setattr(SearchContext, "TRAP_CAP", 0)  # as if the dead end were a large network
    assert ctx.origin_tiers[0][0].edge_id == EdgeId(900, 901, 0) and len(ctx.origin_tiers) > 1
    far = lambda c: forecast_bound.out_of_reach(c, c.origin_tiers[0], c.destination_tiers[0], 3000.0)
    assert not far(ctx)
    costs = []
    for minutes in (0, 10):
        at = ctx.for_departure(DEPART + timedelta(minutes=minutes))
        costs.append(search_route(at, BALANCED, UNIT, max_duration_s=3000.0))
        assert costs[-1].path.status == "ok" and costs[-1].path.edges[0] == EdgeId(0, 1, 0)
        assert far(at) and not forecast_bound.out_of_reach(at, at.origin_tiers[0], at.destination_tiers[0], 3001.0)
    assert costs[0].cost == pytest.approx(costs[1].cost)
