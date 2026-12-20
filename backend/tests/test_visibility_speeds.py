"""Visibility-dependent speeds inside the time-dependent search.

The speed model (``pathfinding.speed.SightDistanceSpeedModel``) caps a road's
free-flow speed at the speed that can stop within the forecast visibility. It
is a design assumption (IRC stopping-sight-distance parameters), not measured
driving: these tests check the arithmetic and how the search uses it, not that
drivers behave so.

Networks and forecasts come from ``test_fog_scenarios``: the fork's north road
is 9 km at 76.5 km/h free flow, the south road 10 km at 51 km/h.
"""

from datetime import timedelta

import pytest

from pathfinding.costs import ObjectiveWeights
from pathfinding.evaluation import evaluate_route
from pathfinding.schemas import EdgeId
from pathfinding.speed import SightDistanceSpeedModel, VisibilitySpeedModel, risk_basis_from_env, speed_model_from_env
from pathfinding.travel_time import SpeedHook, VisibilityTravelTime, speed_hook_from_env
from test_fog_scenarios import (CLEAR, DEPART, FREE, KM, LAT, LON, best_route, context_of, forecast, fork, network,
                                on_north, side)

TIME_ONLY = ObjectiveWeights(time=1.0, exposure=0.0)
MODEL = SightDistanceSpeedModel()


def kph(mps):
    return mps * 3.6


# --- the speed model ---

def test_the_cap_stops_the_vehicle_within_the_visibility():
    for visibility in (20.0, 50.0, 100.0, 150.0, 300.0):
        cap = MODEL.cap_mps(visibility)
        assert MODEL.stopping_distance_m(cap) == pytest.approx(visibility, rel=1e-9)
    # IRC design values: 2.5 s perception-reaction, f = 0.35.
    assert kph(MODEL.cap_mps(50.0)) == pytest.approx(42.6, abs=0.1)
    assert kph(MODEL.cap_mps(100.0)) == pytest.approx(68.4, abs=0.1)
    assert kph(MODEL.cap_mps(200.0)) == pytest.approx(106.0, abs=0.1)
    assert MODEL.stopping_distance_m(80 / 3.6) == pytest.approx(127.5, abs=0.1)


def test_the_cap_falls_with_visibility_and_has_a_floor():
    caps = [MODEL.cap_mps(v) for v in (0.0, 5.0, 20.0, 60.0, 150.0, 400.0, 1_000.0)]
    assert caps == sorted(caps)
    assert kph(caps[0]) == pytest.approx(MODEL.min_kph)
    assert MODEL.limit(None) is None  # unknown visibility: no cap, counted as unknown


def test_clear_air_keeps_the_free_flow_speed():
    assert MODEL.speed(20.0, MODEL.limit(20_000.0)) == 20.0
    assert MODEL.speed(30.0, MODEL.NEUTRAL) == 30.0


def test_the_environment_chooses_the_model(monkeypatch):
    monkeypatch.delenv("FOGROUTE_VISIBILITY_SPEEDS", raising=False)
    monkeypatch.delenv("FOGROUTE_FOG_RISK_BASIS", raising=False)
    assert isinstance(speed_model_from_env(), SightDistanceSpeedModel) and risk_basis_from_env() == "distance"
    monkeypatch.setenv("FOGROUTE_VISIBILITY_SPEEDS", "table")
    assert isinstance(speed_model_from_env(), VisibilitySpeedModel)
    monkeypatch.setenv("FOGROUTE_VISIBILITY_SPEEDS", "off")
    assert speed_model_from_env() is None and speed_hook_from_env() is None
    monkeypatch.setenv("FOGROUTE_VISIBILITY_SPEEDS", "sight")
    monkeypatch.setenv("FOGROUTE_FOG_RISK_BASIS", "time")
    hook = speed_hook_from_env()
    assert isinstance(hook, SpeedHook) and hook.describe()["fog_risk_basis"] == "time"


# --- travel times ---

def two_roads(visibility):
    """A 76.5 km/h road and a 51 km/h one, side by side under one forecast."""
    graph = network([(0, 1, [(LAT, LON), (LAT, LON + 5 * KM)], 90, {}),
                     (2, 3, [(LAT + 0.05, LON), (LAT + 0.05, LON + 5 * KM)], 60, {})])
    travel = VisibilityTravelTime(FREE, forecast(visibility, graph), spacing_m=250)
    return graph.edges[EdgeId(0, 1, 0)], graph.edges[EdgeId(2, 3, 0)], travel


def speed_on(edge, travel, when=DEPART):
    return kph(edge.length_m / travel.traversal_seconds(edge, when))


def test_clear_roads_take_free_flow_time():
    fast, slow, travel = two_roads(lambda lat, lon, m: CLEAR)
    for edge in (fast, slow):
        assert travel.traversal_seconds(edge, DEPART) == pytest.approx(FREE.traversal_seconds(edge, DEPART), rel=1e-12)


def test_low_visibility_slows_a_road_only_above_its_cap():
    """100 m allows 68.4 km/h: the 76.5 km/h road slows to it, the 51 km/h road does not."""
    fast, slow, travel = two_roads(lambda lat, lon, m: 100.0)
    assert speed_on(fast, travel) == pytest.approx(68.4, abs=0.1)
    assert speed_on(slow, travel) == pytest.approx(51.0, rel=1e-9)
    fast, slow, travel = two_roads(lambda lat, lon, m: 30.0)  # 30 m: 30 km/h for both
    assert speed_on(fast, travel) == pytest.approx(speed_on(slow, travel), rel=1e-9)
    assert speed_on(fast, travel) == pytest.approx(kph(MODEL.cap_mps(30.0)), rel=1e-9)


def test_the_forecast_is_read_when_the_vehicle_gets_there():
    """Fog on the second road from minute 5: reached at minute 4 it is clear, at minute 6 it is not."""
    first = [(LAT, LON), (LAT, LON + 5 * KM)]
    second = [first[1], (LAT, LON + 10 * KM)]
    graph = network([(0, 1, first, 90, {}), (1, 2, second, 90, {})])
    field = forecast(lambda lat, lon, m: 40.0 if lon > LON + 5.2 * KM and m >= 5 else CLEAR, graph)
    travel = VisibilityTravelTime(FREE, field, spacing_m=250)
    edge = graph.edges[EdgeId(1, 2, 0)]
    free = FREE.traversal_seconds(edge, DEPART)
    assert travel.traversal_seconds(edge, DEPART + timedelta(minutes=0)) < free * 1.05  # fog comes in late on it
    assert travel.traversal_seconds(edge, DEPART + timedelta(minutes=6)) > free * 1.5


def test_a_slow_first_road_makes_the_next_one_foggier():
    """Arrival times carry through a route: fog that slows the first road delays the
    arrival at the second, into its fog."""
    first = [(LAT, LON), (LAT, LON + 5 * KM)]
    second = [first[1], (LAT, LON + 10 * KM)]
    graph = network([(0, 1, first, 90, {}), (1, 2, second, 90, {})])
    fogs_in = 8.5  # minutes; free flow drives the second road from 3.9 to 7.8, 30 km/h reaches it at 10
    on_first = lambda lat, lon, m: 30.0 if lon <= LON + 5 * KM else (30.0 if m >= fogs_in else CLEAR)
    clear_first = lambda lat, lon, m: CLEAR if lon <= LON + 5 * KM else (30.0 if m >= fogs_in else CLEAR)
    from pathfinding.schemas import Coordinate
    origin, destination = (Coordinate(graph.nodes[n].lat, graph.nodes[n].lon) for n in (0, 2))
    routes = {}
    for name, fog in (("fog on the first road", on_first), ("clear first road", clear_first)):
        ctx = context_of(graph, fog, slowed=True, origin=origin, destination=destination)
        route = best_route(graph, fog, TIME_ONLY, slowed=True, origin=origin, destination=destination)
        assert route is not None
        routes[name] = route
        assert ctx.travel_time.source == "visibility_adjusted_free_flow"
    slow, quick = (routes[k].traversals[-1] for k in ("fog on the first road", "clear first road"))
    assert slow.edge_id == quick.edge_id == EdgeId(1, 2, 0)
    assert quick.entry_time < DEPART + timedelta(minutes=fogs_in) < slow.entry_time
    # The second road is free flow when reached early and fog-bound when reached late.
    free = FREE.traversal_seconds(graph.edges[EdgeId(1, 2, 0)], DEPART) * (quick.end_fraction - quick.start_fraction)
    assert quick.duration_s == pytest.approx(free, rel=0.02)
    assert slow.duration_s > 2 * quick.duration_s


# --- the search ---

def dense_north(lat, lon, m):
    return 30.0 if on_north(lat) else CLEAR


def test_speeds_change_which_route_is_fastest():
    """Fog at 30 m caps the far part of the north road at 30 km/h, below the
    south road's 51 km/h: the clear south road is then faster. At free flow the
    north road would be."""
    free = best_route(fork(), dense_north, TIME_ONLY)
    slowed = best_route(fork(), dense_north, TIME_ONLY, slowed=True)
    assert side(free) == "north" and side(slowed) == "south"
    assert slowed.metrics.drive_s > free.metrics.drive_s


def test_without_fog_the_answer_is_the_free_flow_one():
    free = best_route(fork(), lambda lat, lon, m: CLEAR, TIME_ONLY)
    slowed = best_route(fork(), lambda lat, lon, m: CLEAR, TIME_ONLY, slowed=True)
    assert [t.edge_id for t in free.traversals] == [t.edge_id for t in slowed.traversals]
    assert slowed.metrics.drive_s == pytest.approx(free.metrics.drive_s, rel=1e-12)
    assert slowed.free_flow_s == pytest.approx(slowed.metrics.drive_s, rel=1e-12)


@pytest.mark.parametrize("basis", ["distance", "time"])
def test_slowing_adds_risk_only_on_the_time_basis(basis):
    """The same foggy road, driven at free flow and capped: the distance basis gives
    both the same fog risk; the time basis charges the capped drive more."""
    graph = fork()
    fog = dense_north
    field = forecast(fog, graph)
    capped = VisibilityTravelTime(FREE, field, spacing_m=250, risk_basis=basis)
    edge = next(e for e in graph.edges.values() if on_north(e.geometry[0].lat) and on_north(e.geometry[-1].lat))
    driven = capped.traversal_seconds(edge, DEPART)
    free = FREE.traversal_seconds(edge, DEPART)
    assert driven > 1.5 * free
    weight = capped.risk_seconds(edge, 0.0, 1.0, driven)
    risk = field.evaluate(edge, DEPART, DEPART + timedelta(seconds=driven),
                          **({} if weight is None else {"weight_s": weight})).cost
    at_free_flow = field.evaluate(edge, DEPART, DEPART + timedelta(seconds=free)).cost
    if basis == "distance":
        assert risk == pytest.approx(at_free_flow, rel=1e-6)
    else:
        assert risk == pytest.approx(at_free_flow * driven / free, rel=1e-6)


@pytest.mark.parametrize("seed", range(6))
def test_shortcuts_for_unslowed_roads_change_no_time(seed):
    """Roads nothing in the forecast can slow skip the slot-by-slot sum; every
    answer must still be the summed one."""
    import random
    from test_fog_integration import random_graph
    rng = random.Random(seed)
    graph = random_graph(seed, size=5)
    nodes = sorted(graph.nodes.values(), key=lambda n: n.id)
    patches = [(n.lat, n.lon, rng.choice([25.0, 60.0]), rng.uniform(0, 30)) for n in rng.sample(nodes, 2)]

    def fog(lat, lon, m):
        near = [v for la, lo, v, start in patches if abs(lat - la) + abs(lon - lo) < 0.008 and m >= start]
        return min(near, default=CLEAR)

    field = forecast(fog, graph, hours=1.0)
    assert field.loaded
    quick = VisibilityTravelTime(FREE, field, spacing_m=100)
    summed = VisibilityTravelTime(FREE, field, spacing_m=100)
    summed._never_slowed = lambda *args: False
    summed._corridor_floor = lambda: None
    skipped = 0
    for edge in graph.edges.values():
        for minute in (0, 7, 19, 33, 52):
            when = DEPART + timedelta(minutes=minute)
            for a, b in ((0.0, 1.0), (0.3, 0.8)):
                assert quick.seconds_between(edge, when, a, b) == pytest.approx(summed.seconds_between(edge, when, a, b),
                                                                                rel=1e-12)
        skipped += quick._unslowed.get(edge.id, False) or quick._corridor_floor() is not None and \
            MODEL.speed(quick._free_mps[edge.id], quick._corridor_floor()) >= quick._free_mps[edge.id]
    assert 0 < skipped < len(graph.edges)  # both ways were taken
