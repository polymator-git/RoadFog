"""The fog forecast inside the routing engine: provider, travel times, search, API, navigation.

No test here uses the network: ``forecast`` stands in for the Open-Meteo client.
"""

import asyncio
import math
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from data_pipeline.satellite.insat import InsatJsonFixture
from pathfinding import api, environment, navigation
from pathfinding.costs import ObjectiveWeights, ReferenceScales
from pathfinding.environment import (
    EXPOSURE_FORMULAS, OpenMeteoPredictionProvider, combined_fog_seconds, forecast_exposure, severity_risk_seconds,
    visibility_fog_seconds)
from pathfinding.evaluation import evaluate_route
from pathfinding.visibility import severity as fog_severity
from pathfinding.forecast import FogPrediction, PredictionQuery
from pathfinding.geo import edge_profile, point_at
from pathfinding.prediction import MockFogProvider, PredictionExposureEvaluator, graph_cells, probability_seconds
from pathfinding.schemas import Coordinate
from pathfinding.search.context import SearchContext
from pathfinding.search.forecast_bound import ForecastBound
from pathfinding.search.reference import exhaustive_time_dependent
from pathfinding.search.time_dependent import search_route
from pathfinding.speed import SightDistanceSpeedModel, VisibilitySpeedModel
from pathfinding.travel_time import VisibilityTravelTime, check_fifo
from services import graph_fog_scoring, route_fog, weather_api
from test_api import body, engine
from test_static_search import random_graph
from test_time_dependent import CAR, DEPART, FREE, random_point_on_grid

NOW = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)  # the evening before DEPART


def record(point, when, visibility_m, **weather):
    return {"latitude": point["lat"], "longitude": point["lon"], "source": "Open-Meteo",
            "valid_time": when.isoformat().replace("+00:00", "Z"),
            "temperature_c": 12.0, "dewpoint_c": 4.0, "humidity_percent": 50.0, "wind_speed_kmh": 5.0,
            "cloud_cover_percent": 0.0, "visibility_m": visibility_m, **weather}


class Forecast:
    """Stands in for ``fetch_forecast_for_coordinates``; ``visibility(lat, lon, when)``."""

    def __init__(self, visibility=lambda lat, lon, when: 20_000.0):
        self.visibility, self.calls, self.down, self.delay = visibility, [], False, 0.0

    async def __call__(self, points, start, end):
        self.calls.append((list(points), start, end))
        await asyncio.sleep(self.delay)
        if self.down:
            raise httpx.ConnectError("down")
        hours = int((end - start).total_seconds() // 3600) + 1
        return [record(p, start + timedelta(hours=h), self.visibility(p["lat"], p["lon"], start + timedelta(hours=h)))
                for p in points for h in range(hours)]


@pytest.fixture
def forecast(monkeypatch):
    fake = Forecast()
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake)
    return fake


def provider(**options):
    return OpenMeteoPredictionProvider(now=lambda: NOW, **options)


def ask(p, when, lat=28.0, lon=77.0):
    return p.predict_batch([PredictionQuery(lat, lon, when)])[0]


class RandomVisibility:
    """Visibility that differs per small cell and per minute: hard on any shortcut."""

    source = "random-visibility"

    def __init__(self, seed, unknown=0.0):
        self.seed, self.unknown = seed, unknown

    def prefetch(self, points, start, end):
        pass

    def predict_batch(self, queries):
        out = []
        for q in queries:
            rng = random.Random(f"{self.seed} {q.lat:.6f} {q.lon:.6f} {q.time.timestamp():.0f}")
            known = rng.random() >= self.unknown
            out.append(FogPrediction(q.time, self.source, visibility_m=rng.choice([100, 400, 900, 1500, 4000, 20_000])
                                     if known else None, status="ok" if known else "unavailable"))
        return out


def random_field(seed, graph=None, unknown=0.0):
    field = PredictionExposureEvaluator(RandomVisibility(seed, unknown), exposure_of=visibility_fog_seconds,
                                        units="test", cell_deg=0.004, slot_s=60.0, block_cells=1, block_slots=1,
                                        linear=True)
    if graph is not None:
        field.prepare(graph, DEPART, DEPART + timedelta(hours=1))
    return field


# --- travel time ---

@pytest.mark.parametrize("model", [SightDistanceSpeedModel(), SightDistanceSpeedModel(reaction_s=6.0),
                                   VisibilitySpeedModel()], ids=["sight", "sight_slow", "table"])
@pytest.mark.parametrize("seed", range(6))
def test_visibility_travel_time_is_exact_and_fifo(seed, model):
    """Against small-step simulation of the same speed field, and never overtaking."""
    graph = random_graph(seed, size=4)
    travel = VisibilityTravelTime(FREE, random_field(seed, graph), model, spacing_m=100)
    rng = random.Random(seed)
    for edge in rng.sample(sorted(graph.edges.values(), key=lambda e: e.id), 5):
        a, b = sorted((rng.random(), rng.random()))
        entry = DEPART + timedelta(seconds=rng.uniform(0, 600))
        speed = FREE.speed_kph(edge)[0] / 3.6
        profile = edge_profile(edge.geometry)
        pieces = math.ceil(edge.length_m / 100)
        t, x, dt = 0.0, a * edge.length_m, 0.02
        while x < b * edge.length_m:
            k = min(int(x / edge.length_m * pieces), pieces - 1)
            when = entry + timedelta(seconds=t)
            cell = travel.field.cell_of(point_at(edge.geometry, profile, (k + 0.5) / pieces))
            visibility = travel.field.visibility_in(cell, math.floor(when.timestamp() / 60))
            x += model.speed(speed, travel.limit_of(visibility)) * dt
            t += dt
        assert travel.seconds_between(edge, entry, a, b) == pytest.approx(t, abs=0.1 + 0.002 * t)
        assert check_fifo(travel, edge, DEPART, DEPART + timedelta(minutes=12), timedelta(seconds=1.7)) is None
        # A road summed in pieces can round an ulp below length / speed; the
        # search's bounds keep a 1e-9 margin (context.BOUND_SAFETY) for that.
        assert travel.min_seconds(edge) <= travel.traversal_seconds(edge, entry) * (1 + 1e-12)


# --- search correctness ---

# Speed models x fog-risk bases. The harsh model slows most foggy roads of the
# random networks, so caps of different speeds, chains and hops all come up.
HARSH = SightDistanceSpeedModel(reaction_s=6.0, friction=0.2)
SPEEDS = {"sight": (SightDistanceSpeedModel(), "distance"), "harsh": (HARSH, "distance"),
          "harsh_time": (HARSH, "time"), "table": (VisibilitySpeedModel(), "distance")}


@pytest.mark.parametrize("speeds", sorted(SPEEDS))
@pytest.mark.parametrize("unknown", [0.0, 0.1])
@pytest.mark.parametrize("seed", range(12))
def test_search_matches_the_exhaustive_oracle_with_visibility_speeds(seed, unknown, speeds):
    graph = random_graph(seed, size=4)
    rng = random.Random(500 + seed)
    origin, destination = random_point_on_grid(rng), random_point_on_grid(rng)
    field = random_field(seed, graph, unknown)
    assert (field.exposure_floor >= 0) and field.coverage() == (DEPART, DEPART + timedelta(hours=1))
    model, basis = SPEEDS[speeds]
    travel = VisibilityTravelTime(FREE, field, model, spacing_m=100, risk_basis=basis)
    context = SearchContext(graph, CAR, travel, field, DEPART, origin, destination, max_snap_m=600)
    if not context.origin_tiers or not context.destination_tiers:
        pytest.skip("no road near an endpoint")
    unit = ReferenceScales(1.0, 1.0, 1.0)
    for weights in (ObjectiveWeights(time=1.0), ObjectiveWeights(time=1.0, exposure=2.0)):
        free = search_route(context, ObjectiveWeights(time=1.0), unit)
        if free.path.status != "ok":
            pytest.skip("not connected")
        assert free.stats.mode == "fifo"
        horizon = 1.4 * (free.arrival - DEPART).total_seconds() + 1
        found = search_route(context, weights, unit, time_resolution_s=0, max_duration_s=horizon)
        truth = exhaustive_time_dependent(graph, CAR, context.origin_tiers[0], context.destination_tiers[0], DEPART,
                                          travel, field, weights, unit, max_duration_s=horizon)
        if truth is None or found.path.status != "ok" or found.path.origin not in context.origin_tiers[0] \
                or found.path.destination not in context.destination_tiers[0]:
            continue
        assert found.cost == pytest.approx(truth[0], rel=1e-9)
        replay = evaluate_route(graph, found.path, DEPART, travel, field, policy=CAR)
        assert replay.arrival == found.arrival and replay.valid


def test_forecast_bounds_only_save_work():
    """The same answer with the forecast-aware bound, the floor alone and neither, for ever more work."""
    graph = random_graph(5003, size=13)
    clearish = PredictionExposureEvaluator(RandomVisibility(1), units="test", cell_deg=0.004, slot_s=60.0,
                                           exposure_of=lambda p, s: 0.3 * s + visibility_fog_seconds(p, s), linear=True)
    clearish.prepare(graph, DEPART, DEPART + timedelta(hours=1))
    assert clearish.exposure_floor == pytest.approx(0.3, rel=1e-6)
    context = SearchContext(graph, CAR, FREE, clearish, DEPART, Coordinate(28.002, 77.002), Coordinate(28.055, 77.055),
                            max_snap_m=600)
    args = (ObjectiveWeights(time=1.0, exposure=1.0), ReferenceScales(1.0, 1.0, 1.0))
    horizon = 1.3 * (search_route(context, ObjectiveWeights(time=1.0), args[1]).arrival - DEPART).total_seconds()

    def run():
        return search_route(context, *args, time_resolution_s=0, max_duration_s=horizon, max_labels_per_state=10**6)

    forecast = run()
    clearish.loaded = False
    floor = run()
    clearish.exposure_floor = 0.0
    plain = run()
    assert all(r.path.status == "ok" and r.stats.exact for r in (forecast, floor, plain))
    assert forecast.cost == pytest.approx(plain.cost, rel=1e-12) == floor.cost
    assert forecast.stats.expanded < floor.stats.expanded < plain.stats.expanded


def test_tolerance_is_a_guarantee_and_is_reported():
    for seed in range(8):
        graph = random_graph(seed, size=7)
        field = random_field(seed, graph)
        context = SearchContext(graph, CAR, VisibilityTravelTime(FREE, field, spacing_m=100), field, DEPART,
                                Coordinate(28.001, 77.001), Coordinate(28.028, 77.028), max_snap_m=600)
        unit = ReferenceScales(1.0, 1.0, 1.0)
        fastest = search_route(context, ObjectiveWeights(time=1.0), unit)
        if fastest.path.status != "ok":
            continue
        options = dict(time_resolution_s=0, max_duration_s=1.3 * (fastest.arrival - DEPART).total_seconds())
        weights = ObjectiveWeights(time=0.1, exposure=1.0)
        loose = search_route(context, weights, unit, tolerance=0.1, **options)
        best = search_route(context, weights, unit, **options)
        assert best.cost - 1e-9 <= loose.cost <= 1.1 * best.cost + 1e-9
        assert best.stats.exact and not loose.stats.exact
        assert any("up to 10%" in w for w in loose.path.warnings)
        capped = search_route(context, weights, unit, max_labels=3, **options)
        assert capped.stats.truncated and capped.path.status == "ok"  # falls back to a route it knows


def test_a_long_search_settles_for_a_route_proven_close_and_says_how_close(monkeypatch):
    from pathfinding.search import time_dependent

    monkeypatch.setattr(time_dependent, "SETTLE_AFTER", 1)
    monkeypatch.setattr(time_dependent, "SETTLE_GAP", 1e6)
    settled = 0
    for seed in range(12):
        graph = random_graph(seed, size=7)
        field = random_field(seed, graph)
        context = SearchContext(graph, CAR, VisibilityTravelTime(FREE, field, spacing_m=100), field, DEPART,
                                Coordinate(28.001, 77.001), Coordinate(28.028, 77.028), max_snap_m=600)
        unit = ReferenceScales(1.0, 1.0, 1.0)
        fastest = search_route(context, ObjectiveWeights(time=1.0), unit)
        if fastest.path.status != "ok":
            continue
        options = dict(time_resolution_s=0, max_labels_per_state=10**6,
                       max_duration_s=1.3 * (fastest.arrival - DEPART).total_seconds())
        weights = ObjectiveWeights(time=0.1, exposure=1.0)
        early = search_route(context, weights, unit, tolerance=0.001, **options)
        best = search_route(context, weights, unit, **options)  # no tolerance: never settles
        assert best.stats.exact and best.cost <= early.cost + 1e-9
        assert early.cost <= (1 + early.stats.gap) * best.cost + 1e-9 and not early.stats.truncated
        if any("little left to gain" in w for w in early.path.warnings):
            settled += 1
            assert early.stats.gap > 0.001 and not early.stats.exact
    assert settled >= 3


@pytest.mark.parametrize("speeds", [*sorted(SPEEDS), None])
@pytest.mark.parametrize("seed", range(6))
def test_forecast_bound_is_admissible_along_real_routes(seed, speeds):
    """From every node of a route, whenever it passes, the bound is below the cost still paid."""
    graph = random_graph(seed, size=6)
    field = random_field(seed, graph)
    travel = (VisibilityTravelTime(FREE, field, SPEEDS[speeds][0], spacing_m=100, risk_basis=SPEEDS[speeds][1])
              if speeds else FREE)
    context = SearchContext(graph, CAR, travel, field, DEPART, Coordinate(28.001, 77.001), Coordinate(28.024, 77.024),
                            max_snap_m=600)
    unit, checked = ReferenceScales(1.0, 1.0, 1.0), 0
    origins, destinations = context.origin_tiers[0], context.destination_tiers[0]
    fastest = search_route(context, ObjectiveWeights(time=1.0), unit)
    if fastest.path.status != "ok":
        pytest.skip("not connected")
    horizon = 1.5 * (fastest.arrival - DEPART).total_seconds() + 60
    rng = random.Random(seed)
    for _ in range(6):
        factors = {e: rng.uniform(1, 2) for e in graph.edges if rng.random() < 0.2}
        weights = ObjectiveWeights(time=rng.uniform(0.01, 1), distance=rng.choice([0, 0.1]), exposure=rng.uniform(0.1, 3))
        r = search_route(context, weights, unit, time_resolution_s=0, max_duration_s=horizon, edge_factors=factors)
        if r.path.origin not in origins or r.path.destination not in destinations:
            continue
        bound = ForecastBound(context, origins, destinations, weights.time, weights.distance, weights.exposure,
                              factors, horizon)
        replay = evaluate_route(graph, r.path, DEPART, travel, field, policy=CAR)
        costs = [factors.get(t.edge_id, 1.0) * (weights.time * t.duration_s + weights.distance * t.length_m
                                                + weights.exposure * t.exposure.cost) for t in replay.traversals]
        for k, t in enumerate(replay.traversals[:-1]):
            rest = bound.remaining(t.edge_id.v, (t.exit_time - DEPART).total_seconds())
            assert rest is not None and rest <= sum(costs[k + 1:]) + 1e-9
            checked += 1
    assert checked


def test_prepared_cells_hold_every_point_of_every_road():
    graph = random_graph(3, size=7)
    cells = set(graph_cells(graph, 0.003))
    for edge in graph.edges.values():
        profile = edge_profile(edge.geometry)
        for k in range(40):
            p = point_at(edge.geometry, profile, (k + 0.5) / 40)
            assert (math.floor(p.lat / 0.003), math.floor(p.lon / 0.003)) in cells


def test_large_corridors_are_sampled_on_a_coarser_lattice():
    graph = random_graph(3, size=7)
    fine, asked = len(graph_cells(graph, 0.003)), []

    class Service:
        interruptible = True

        def prefetch(self, points, start, end, **limits):
            asked.append(len(points))

        def predict_batch(self, queries):
            return [FogPrediction(q.time, "x", visibility_m=100.0) for q in queries]

    def prepared(limit):
        field = PredictionExposureEvaluator(Service(), cell_deg=0.003, slot_s=3600, max_cells=limit)
        field.prepare(graph, DEPART, DEPART + timedelta(hours=2))
        return field

    assert prepared(None).cell_deg == prepared(fine).cell_deg == 0.003
    coarse = prepared(fine - 1)
    assert coarse.cell_deg == pytest.approx(0.009) and asked[-1] <= fine - 1
    edge = next(iter(graph.edges.values()))
    assert coarse.only_cell(edge) is None or coarse.only_cell(edge) in graph_cells(graph, coarse.cell_deg)
    assert prepared(2).cell_deg > 0.009


def test_the_forecast_can_start_before_the_roads_are_read():
    asked = []

    class Service:
        interruptible = True

        def prefetch(self, points, start, end, **limits):
            asked.append({(round(p.lat, 6), round(p.lon, 6)) for p in points})

        def predict_batch(self, queries):
            return [FogPrediction(q.time, "x", visibility_m=100.0) for q in queries]

    lat, lon = (a.ravel() for a in np.meshgrid(np.arange(28, 29, 0.05) + 0.02, np.arange(77, 78, 0.05) + 0.02))
    period = DEPART, DEPART + timedelta(hours=2)
    field = lambda limit: PredictionExposureEvaluator(Service(), cell_deg=0.1, slot_s=3600, max_cells=limit)
    assert field(500).anticipate(lat, lon, *period) and len(asked[-1]) == 100
    assert (28.05, 77.05) in asked[-1]
    count = len(asked)
    assert not field(100).anticipate(lat, lon, *period) and len(asked) == count  # the roads may need either lattice
    assert field(40).anticipate(lat, lon, *period) and len(asked[-1]) < 40
    assert not PredictionExposureEvaluator(MockFogProvider([], DEPART)).anticipate(lat, lon, *period)


# --- provider ---

def test_forecast_hour_is_the_nearest_one_whatever_the_query_order(forecast):
    forecast.visibility = lambda lat, lon, when: 1_000.0 * (1 + when.hour)
    for order in ((29, 31), (31, 29)):
        p = provider()
        answers = {m: ask(p, NOW.replace(hour=3, minute=m)) for m in order}
        assert answers[29].valid_time.hour == 3 and answers[29].visibility_m == 4_000
        assert answers[31].valid_time.hour == 4 and answers[31].visibility_m == 5_000


def test_heuristic_scores_never_pass_as_probabilities(forecast):
    p = ask(provider(), NOW)
    assert p.status == "ok" and p.probability is None and p.confidence is None and p.risk_score is not None
    assert probability_seconds(p, 60.0) is None


def test_clear_air_has_no_fog_exposure_under_the_default_index(forecast):
    p = ask(provider(), NOW)
    assert visibility_fog_seconds(p, 100.0) == 0.0
    assert combined_fog_seconds(p, 100.0) > 5.0  # why "combined" is not the default
    assert severity_risk_seconds(p, 100.0) == 0.0  # the default: no fog risk at 1 km and beyond


def test_one_download_serves_concurrent_requests(forecast):
    forecast.delay = 0.05
    p, answers = provider(), []
    points = [Coordinate(28 + 0.1 * i, 77.0) for i in range(5)]

    def request():
        p.prefetch(points, NOW, NOW + timedelta(hours=30))
        answers.append(p.predict_batch([PredictionQuery(q.lat, q.lon, NOW + timedelta(hours=5)) for q in points]))

    threads = [threading.Thread(target=request) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(forecast.calls) == 1 and len(answers) == 8
    assert all(a.status == "ok" for batch in answers for a in batch)


def test_requests_for_other_cells_do_not_wait_for_a_slow_download(forecast):
    forecast.delay = 1.0
    p = provider()
    slow = threading.Thread(target=p.prefetch, args=([Coordinate(28, 77)], NOW, NOW))
    slow.start()
    time.sleep(0.1)
    forecast.delay = 0.0
    began = time.monotonic()
    p.prefetch([Coordinate(29, 77)], NOW, NOW)
    assert time.monotonic() - began < 0.5 and slow.is_alive()
    slow.join()
    assert sorted(points[0]["lat"] for points, _, _ in forecast.calls) == [28.05, 29.05]


def test_a_cancelled_download_stops_and_leaves_the_service_unblamed(forecast):
    forecast.delay = 5.0
    p, cancel = provider(), threading.Event()
    threading.Timer(0.1, cancel.set).start()
    began = time.monotonic()
    waiting = threading.Thread(target=p.prefetch, args=([Coordinate(28, 77)], NOW, NOW))
    threading.Timer(0.05, waiting.start).start()  # another request for the same cell, not cancelled

    def speed_up():
        forecast.delay = 0.0
    threading.Timer(0.08, speed_up).start()
    p.prefetch([Coordinate(28, 77)], NOW, NOW, stop=cancel.is_set)
    assert time.monotonic() - began < 1.0 and p.stats["failures"] == 0
    waiting.join(2)
    assert len(forecast.calls) == 2 and ask(p, NOW).status == "ok"  # the other one asked for itself


def test_prefetch_respects_the_time_left(forecast):
    forecast.delay = 5.0
    p, began = provider(), time.monotonic()
    p.prefetch([Coordinate(28, 77)], NOW, NOW, timeout_s=0.2)
    assert time.monotonic() - began < 1.0
    assert ask(p, NOW).status == "unavailable"


def test_a_forecast_kept_through_an_outage_is_reported_stale(forecast):
    place, p = [Coordinate(28, 77)], provider(ttl_s=0.0, retry_s=30.0)
    p.prefetch(place, NOW, NOW)
    fresh = p.freshness(place, NOW, NOW)
    assert not fresh["stale"] and fresh["retrieved_at"] == NOW and fresh["missing_share"] == 0
    forecast.down = True
    p.prefetch(place, NOW, NOW)
    assert ask(p, NOW).status == "ok" and p.freshness(place, NOW, NOW)["stale"]
    nothing = p.freshness([Coordinate(35, 77)], NOW, NOW)
    assert nothing["retrieved_at"] is None and nothing["missing_share"] == 1 and not nothing["stale"]


def test_outage_is_unknown_and_not_retried_by_every_request(forecast):
    forecast.down = True
    p = provider(retry_s=0.2)
    assert ask(p, NOW).status == ask(p, NOW).status == "unavailable"
    assert len(forecast.calls) == 1
    forecast.down = False
    time.sleep(0.25)
    assert ask(p, NOW).status == "ok"


def test_a_recent_forecast_survives_an_outage_but_an_old_one_does_not(forecast, monkeypatch):
    p = provider(ttl_s=0.0, retry_s=0.0)  # every query asks again
    assert ask(p, NOW).status == "ok"
    forecast.down = True
    assert ask(p, NOW).status == "ok"
    monkeypatch.setattr(environment, "MAX_STALE_S", 0.0)
    assert ask(p, NOW).status == "unavailable"


def test_missing_or_invalid_visibility_is_unknown_exposure(forecast):
    for bad in (None, -5.0, math.nan):
        forecast.visibility = lambda lat, lon, when: bad
        assert visibility_fog_seconds(ask(provider(), NOW), 60.0) is None


def test_a_hung_service_is_cut_off(forecast):
    forecast.delay = 5.0
    began = time.monotonic()
    assert ask(provider(timeout_s=0.1), NOW).status == "unavailable"
    assert time.monotonic() - began < 2


def satellite(when):
    return InsatJsonFixture({"valid_time": when.isoformat(), "pixels": [{"lat": 28.05, "lon": 77.05, "fog_flag": 1}]})


def test_satellite_evidence_only_touches_its_own_hour_and_place(forecast):
    """Attachment of satellite_features/satellite_fog_indicator to a record
    is still scoped correctly by time and place (age window, pixel
    location) -- that plumbing is unchanged. Risk score itself no longer
    differs: satellite_fog_weight defaults to 0.0 (Phase 2 deferral, no real
    MOSDAC product has ever validated the INSAT adapter -- see
    data_pipeline/satellite/insat.py's module docstring), so even correctly-
    attached, in-scope satellite evidence has zero effect on risk by default."""
    plain, seen = provider(), provider(satellite_provider=satellite(NOW))
    assert ask(seen, NOW).risk_score == ask(plain, NOW).risk_score  # attached, but inert by default
    assert ask(seen, NOW).satellite_features["fog_flag"] == 1       # attachment itself still works
    later = NOW + timedelta(hours=3)
    assert ask(seen, later).risk_score == ask(plain, later).risk_score and ask(seen, later).satellite_features is None
    assert ask(seen, NOW, lat=29.0).risk_score == ask(plain, NOW, lat=29.0).risk_score


def test_a_satellite_fixture_makes_the_whole_forecast_synthetic(forecast):
    assert not api.is_synthetic(forecast_exposure(provider()))
    assert api.is_synthetic(forecast_exposure(provider(satellite_provider=satellite(NOW))))


# --- weather client ---

class Client:
    """Stands in for ``httpx.AsyncClient``."""

    def __init__(self, status=200):
        self.status, self.requests = status, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params):
        self.requests.append(params)
        answers = [{"latitude": 0, "longitude": 0,
                    "hourly": {"time": [params["start_date"] + "T00:00"], "visibility": [float(lat)]}}
                   for lat in params["latitude"].split(",")]
        return httpx.Response(self.status, json=answers if len(answers) > 1 else answers[0],
                              request=httpx.Request("GET", url))


def fetch(monkeypatch, points, start, end, client):
    monkeypatch.setattr(weather_api.httpx, "AsyncClient", lambda **options: client)
    return asyncio.run(weather_api.fetch_forecast_for_coordinates(points, start, end))


def test_weather_client_splits_dedupes_and_asks_for_the_days_needed(monkeypatch):
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    points = [{"lat": 10 + i / 10, "lon": 75.0 + j} for i in range(106) for j in range(5)]
    c = Client()
    start = today + timedelta(days=4)
    records = fetch(monkeypatch, points + points[:50], start, start + timedelta(hours=3), c)
    assert [len(r["latitude"].split(",")) for r in c.requests] == [100, 100, 100, 100, 100, 30]
    assert c.requests[0]["start_date"] == today.date().isoformat() and c.requests[0]["end_date"] >= start.date().isoformat()
    assert all(r["visibility_m"] == pytest.approx(r["latitude"]) for r in records)  # answers stay with their points
    assert fetch(monkeypatch, points[:1], today + timedelta(days=40), today + timedelta(days=41), Client()) == []


def test_weather_client_does_not_hammer_a_refused_request(monkeypatch):
    c = Client(status=429)
    for _ in range(2):  # remembered, too
        with pytest.raises(weather_api.ForecastUnavailable) as no:
            fetch(monkeypatch, [{"lat": 28, "lon": 77}], NOW, NOW, c)
        assert no.value.problem.reason == "quota_exhausted"
    assert len(c.requests) == 1


def test_graph_scoring_refuses_graphs_that_would_burn_the_quota(monkeypatch):
    monkeypatch.setattr(graph_fog_scoring, "MAX_FORECAST_POINTS", 3)
    with pytest.raises(ValueError, match="forecast points"):
        asyncio.run(graph_fog_scoring.score_route({"coordinates": [[77.0, 28.0], [77.2, 28.2]]}, NOW))


def test_route_fog_builds_edges():
    points = [{"latitude": 28.0, "longitude": 77.0}, {"latitude": 28.1, "longitude": 77.0}]
    scored = [{"point_index": i, "combined_road_risk_score": 40.0, "predicted_visibility_m": 900.0,
               "risk_category": "MODERATE"} for i in range(2)]
    edge, = route_fog.build_edge_forecast({"sampled_points": points}, scored)
    assert edge["length_m"] == pytest.approx(11_119, abs=5) and edge["combined_edge_risk_score"] == 40.0


# --- API ---

@pytest.fixture
def open_meteo(forecast, monkeypatch):
    """The model as ``main`` registers it, on the in-memory road network."""
    monkeypatch.setattr(api, "EXPOSURE_MODELS", dict(api.EXPOSURE_MODELS))
    monkeypatch.setattr(api, "TRAVEL_TIME_HOOKS", dict(api.TRAVEL_TIME_HOOKS))
    monkeypatch.setattr(environment, "satellite_from_env", lambda: None)
    registered = environment.register_open_meteo()
    monkeypatch.setattr(registered, "_now", lambda: NOW)
    return forecast


def request_body(**extra):
    b = body()
    b["exposure"] = {"model": "open_meteo"}
    b["options"] = {**b.get("options", {}), "include_segments": True, "include_geometry": True}
    return {**b, **extra}


def asked_once(forecast) -> bool:
    """No place was downloaded twice, though the early download and the one for the roads may share the work."""
    places = [(p["lat"], p["lon"]) for points, *_ in forecast.calls for p in points]
    return bool(places) and len(places) == len(set(places)) and len(forecast.calls) <= 2


def http(roads=None):
    import main
    e, _ = engine(roads)
    main.app.dependency_overrides[api.get_engine] = lambda: e
    return TestClient(main.app)


@pytest.fixture(autouse=True)
def clean_app():
    yield
    import main
    main.app.dependency_overrides.clear()
    navigation._sessions.clear()


def test_open_meteo_plan_end_to_end(open_meteo):
    open_meteo.visibility = lambda lat, lon, when: 300.0
    r = http().post("/api/v1/optimize-route", json=request_body()).json()
    assert r["status"] == "ok" and r["recommended"]
    assert r["synthetic_exposure"] is False and not any("SYNTHETIC" in w for w in r["warnings"])
    assert r["provenance"]["exposure"] == {"model": "open_meteo", "source": "prediction:open-meteo",
                                           "units": "fog-risk seconds (visibility severity)", "synthetic": False,
                                           "calibrated_probability": False, "grid_deg": 0.1}
    assert r["coverage"]["roads"]["status"] == "connected" and r["coverage"]["forecast"]["status"] == "full"
    assert r["provenance"]["travel_time"] == "visibility_adjusted_free_flow"
    assert r["provenance"]["speed_model"] == {"model": "stopping_sight_distance", "reaction_s": 2.5,
                                              "friction": 0.35, "min_kph": 10.0, "fog_risk_basis": "distance"}
    assert "reduced where low visibility is forecast" in r["disclaimer"]
    # 300 m stops a car from 135 km/h: no road here is slowed.
    assert all(route["fog_delay_s"] == 0 for route in r["routes"])
    assert asked_once(open_meteo)  # one download for the whole corridor, none per road
    route = r["routes"][0]
    # 300 m is moderate fog: severity(300) fog-risk seconds per second driven
    assert route["exposure"]["value"] == pytest.approx(fog_severity(300.0) * route["drive_s"], rel=1e-2)
    summary = route["fog_summary"]
    assert summary["minimum_visibility_m"] == 300 and summary["worst_band"] == "moderate"
    assert summary["low_visibility_s"] == pytest.approx(route["drive_s"], rel=1e-3)
    assert summary["first_low_visibility"]["after_s"] == 0 and summary["unknown_segments"] == 0
    # The objective is travel time plus fog weight x fog-risk seconds, both in seconds.
    cost = route["cost_breakdown"]
    assert cost["time_s"] == pytest.approx(route["total_s"], rel=1e-3)
    assert cost["fog_s"] == pytest.approx(cost["fog_weight"] * route["exposure"]["value"], rel=1e-3)
    assert cost["total_s"] == pytest.approx(cost["time_s"] + cost["fog_s"], rel=1e-3)
    for s in route["segments"]:
        assert s["visibility_band"] == "moderate" and s["data_source"] == "open-meteo"
        assert s["fog_risk_rate"] == pytest.approx(fog_severity(300.0), abs=1e-3)
        # The forecast hour is the one nearest to when the vehicle is there.
        assert abs(datetime.fromisoformat(s["data_valid_time"]) - datetime.fromisoformat(s["entry"])) <= timedelta(minutes=31)

    open_meteo.visibility = lambda lat, lon, when: 20_000.0
    environment.register_open_meteo()._now = lambda: NOW
    clear = http().post("/api/v1/optimize-route", json=request_body()).json()
    assert clear["routes"][0]["exposure"]["value"] == 0
    fastest = next(x for x in r["routes"] if "fastest" in x["roles"])
    # Stopping sight distance at 300 m allows more than any road's speed here.
    assert fastest["drive_s"] == pytest.approx(clear["routes"][0]["drive_s"], rel=1e-6)


def test_default_time_bucket_follows_the_forecast_unless_the_client_sets_one(open_meteo, monkeypatch):
    seen = []
    e, _ = engine()
    plan = e.plan
    monkeypatch.setattr(e, "plan", lambda request, *a, **k: (seen.append(request.time_resolution_s), plan(request, *a, **k))[1])
    for model, options in (("open_meteo", {}), ("open_meteo", {"time_resolution_s": 60}), ("synthetic", {})):
        b = {**body(), "exposure": {"model": model}, "options": options}
        assert api.optimize(api.OptimizeRouteRequest.model_validate(b), e)["status"] == "ok"
    assert seen == [300.0, 60.0, 60.0]


def test_outage_gives_an_unranked_route_not_a_clear_one(open_meteo):
    open_meteo.down = True
    r = http().post("/api/v1/optimize-route", json=request_body()).json()
    assert r["status"] == "ok" and r["recommended"] is None
    assert asked_once(open_meteo)  # an outage is not asked about again
    assert r["coverage"]["roads"]["status"] == "connected" and r["coverage"]["forecast"]["status"] == "none"
    assert r["routes"][0]["exposure"]["value"] is None and r["routes"][0]["exposure"]["status"] != "ok"
    assert r["routes"][0]["fog_summary"]["worst_band"] == "unknown"
    assert all(s["visibility_band"] == "unknown" and s["fog_risk_rate"] is None for s in r["routes"][0]["segments"])


@pytest.mark.parametrize("late", [timedelta(0), timedelta(days=20)], ids=["outage", "beyond the forecast"])
def test_a_departure_window_without_a_forecast_still_gives_a_route(open_meteo, late):
    open_meteo.down = not late
    leave = DEPART + late
    r = http().post("/api/v1/optimize-route", json=request_body(
        departure_time=leave.isoformat(), latest_departure=(leave + timedelta(hours=2)).isoformat())).json()
    assert r["status"] == "ok" and r["routes"] and r["recommended"] is None
    assert r["routes"][0]["exposure"]["value"] is None
    assert r["departure_optimisation"]["status"] == "no_forecast" and r["departure_optimisation"]["best"] is None
    assert datetime.fromisoformat(r["routes"][0]["departure"]) == leave  # nothing to choose another by
    assert any("departure times cannot be compared" in w for w in r["warnings"])


def test_no_search_is_made_where_every_way_has_an_unknown_stretch(open_meteo, monkeypatch):
    """Proving it by searching took half a minute on a real corridor."""
    from pathfinding.search import time_dependent

    modes, real = [], time_dependent._Search.run
    monkeypatch.setattr(time_dependent._Search, "run",
                        lambda self, *a: modes.append(self.w_exp) or real(self, *a))
    open_meteo.down = True
    r = http().post("/api/v1/optimize-route", json=request_body()).json()
    assert r["routes"] and modes and not any(modes)


def test_departure_beyond_the_forecast_is_not_scored(open_meteo):
    late = (NOW + timedelta(days=20)).isoformat()
    r = http().post("/api/v1/optimize-route", json=request_body(departure_time=late)).json()
    assert r["recommended"] is None and r["routes"][0]["exposure"]["status"] == "outside_horizon"
    assert open_meteo.calls == []


def test_departure_window_waits_for_forecast_fog_to_clear(open_meteo):
    clears = DEPART.replace(minute=0) + timedelta(hours=2)  # 02:00 hour is clear, so from 01:30
    # These are 20 km/h streets: 10 m (a cap of 12 km/h) slows them, so the fog also lengthens the drive.
    open_meteo.visibility = lambda lat, lon, when: 10.0 if when < clears else 20_000.0
    b = request_body(latest_departure=(DEPART + timedelta(hours=3)).isoformat())
    b["preferences"] = {**b.get("preferences", {}), "wait_weight": 0.0, "exposure_weight": 1.0}
    r = http().post("/api/v1/optimize-route", json=b).json()
    assert r["status"] == "ok" and asked_once(open_meteo)
    best, now = r["departure_optimisation"]["best"], r["departure_optimisation"]["leave_now"]
    assert best["exposure"] == 0 < now["exposure"] and best["drive_s"] < now["drive_s"]
    assert datetime.fromisoformat(best["departure"]) >= clears - timedelta(minutes=30)


def test_synthetic_responses_keep_free_flow_times(open_meteo):
    """The frontend replays synthetic scenarios at other departures, assuming fixed drive times."""
    b = body()
    r = http().post("/api/v1/optimize-route", json=b).json()
    assert r["synthetic_exposure"] is True and open_meteo.calls == []
    assert r["provenance"]["travel_time"] == "free_flow_estimate" and "fog_summary" not in r["routes"][0]
    assert r["disclaimer"] == api.DISCLAIMER


def test_concurrent_open_meteo_requests_agree(open_meteo):
    open_meteo.delay = 0.05
    open_meteo.visibility = lambda lat, lon, when: 300.0 if when.hour % 2 else 3_000.0
    c, answers = http(), []
    threads = [threading.Thread(target=lambda: answers.append(
        c.post("/api/v1/optimize-route", json=request_body()).json())) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(answers) == 6 and asked_once(open_meteo)
    assert all(a["routes"] == answers[0]["routes"] for a in answers)


def test_status_lists_the_model_as_real():
    status = http().get("/api/v1/routing/status").json()
    assert "open_meteo" in status["exposure_models"] and "open_meteo" not in status["synthetic_exposure_models"]
    assert status["algorithms"] == ["time_dependent_astar"]


def test_station_model_without_observations_says_so_without_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("FOGROUTE_METAR_CSV", str(tmp_path / "missing.csv"))
    r = http().get("/api/predict-station/vidp")
    assert r.status_code == 503 and str(tmp_path) not in r.text and "/home" not in r.text


# --- navigation ---

def start_trip(c):
    b = body()
    b["options"]["include_geometry"] = False  # navigation asks for it itself
    started = c.post("/api/v1/navigation/start", json={"route": b, "simulated": True})
    assert started.status_code == 200, started.text
    return started.json()


def report(c, session, point, after_s=1, **extra):
    stamp = (datetime.now(timezone.utc) + timedelta(seconds=after_s)).isoformat()
    return c.post(f"/api/v1/navigation/{session['session_id']}/location",
                  json={"lat": point[0], "lon": point[1], "timestamp": stamp, **extra}).json()


def test_navigation_replans_when_off_the_road_or_stale_but_not_for_driving_along():
    c = http()
    trip = start_trip(c)
    line = trip["route"]["routes"][0]["geometry"]
    assert trip["warning"] == "SIMULATED LOCATION"
    last = len(line) // 2
    along = report(c, trip, line[last], 1)
    assert (along["rerouted"], along["reason"]) == (False, "on_route")
    aside = (line[last][0] + 0.004, line[last][1])  # 440 m away
    # Leaving the road takes three fixes over ten seconds.
    assert report(c, trip, aside, 2)["reason"] == "off_route_unconfirmed"
    assert report(c, trip, aside, 5)["off_route_fixes"] == 2
    assert report(c, trip, aside, 30)["reason"] == "replan_failed: origin_snap_failed"  # tried: no road there
    assert report(c, trip, aside, 31)["reason"] == "off_route_retry_pending"  # not a plan per report
    due = report(c, trip, line[0], navigation.REFRESH_S + 35)
    assert due["rerouted"] and due["reason"] == "forecast_refresh"
    assert report(c, trip, line[0], 3)["reason"] == "out_of_order_position"
    assert c.get(f"/api/v1/navigation/{trip['session_id']}").json()["updates"] >= 1


def test_a_failed_replan_keeps_the_last_good_plan():
    c = http()
    trip = start_trip(c)
    for t in (20, 25, 30):
        lost = report(c, trip, (28.09, 77.09), t)
    assert not lost["rerouted"] and lost["reason"].startswith("replan_failed")
    assert lost["remaining_route"] == trip["route"]


def test_navigation_sessions_are_bounded_and_expire(monkeypatch):
    c = http()
    monkeypatch.setattr(navigation, "MAX_SESSIONS", 1)
    trip = start_trip(c)
    full = c.post("/api/v1/navigation/start", json={"route": body()})
    assert full.status_code == 503 and full.json()["detail"]["code"] == "navigation_full"
    monkeypatch.setattr(navigation, "IDLE_S", -1.0)
    assert c.get(f"/api/v1/navigation/{trip['session_id']}").status_code == 404
    start_trip(c)  # the expired session made room


# --- what the answer says about itself ---

def plan_json(**extra):
    r = http().post("/api/v1/optimize-route", json=request_body(**extra))
    assert r.status_code == 200, r.text
    return r.json()


def test_stretches_cover_each_route_and_agree_with_its_segments(open_meteo):
    open_meteo.visibility = lambda lat, lon, when: 300.0 if lon < 77.01 else 20_000.0
    for route in plan_json()["routes"]:
        runs, segments = route["fog_stretches"], route["segments"]
        assert runs[0]["start"] == route["geometry"][0] and runs[-1]["end"] == route["geometry"][-1]
        assert runs[0]["entry"] == route["departure"] and runs[-1]["exit"] == route["arrival"]
        assert runs[0]["start_m"] == 0 and runs[-1]["end_m"] == pytest.approx(route["length_m"], abs=0.2)
        assert sum(x["exposure"] for x in runs) == pytest.approx(route["exposure"]["value"], abs=0.02)
        for a, b in zip(runs, runs[1:]):
            assert a["level"] != b["level"] and a["exit"] == b["entry"] and a["end"] == b["start"]
            assert a["geometry_start"] < b["geometry_start"]
        assert {x["data_status"] for x in runs} == {"current"} and not any("confidence" in x for x in runs)
        seen = [s["predicted_visibility_m"] for s in segments]
        assert min(x["minimum_visibility_m"] for x in runs) == min(seen)


def test_unknown_fog_is_its_own_level_and_gets_no_recommendation(open_meteo):
    open_meteo.down = True
    r = plan_json()
    assert r["recommended"] is None and r["recommendation"]["route"] is None
    assert "No route is recommended" in r["recommendation"]["reasons"][0]
    for route in r["routes"]:
        run, = route["fog_stretches"]
        assert (run["level"], run["data_status"], run["exposure"]) == ("unknown", "unavailable", None)
    assert r["forecast"]["retrieved_at"] is None and r["forecast"]["missing_share"] == 1


def test_the_recommendation_explains_itself(open_meteo):
    open_meteo.visibility = lambda lat, lon, when: 150.0
    r = plan_json()
    why = r["recommendation"]
    best = next(x for x in r["routes"] if x["id"] == r["recommended"])
    assert why["route"] == best["id"] and why["reasons"]
    if "fastest" in best["roles"]:
        assert why["versus_fastest"] is None and "fastest route" in why["reasons"][0]
    else:
        assert why["versus_fastest"]["extra_drive_s"] == pytest.approx(best["vs_fastest"]["extra_drive_s"], abs=0.2)
    assert any("provisional" in c for c in why["cautions"]) and why["unknown_m"] == 0
    assert why["search"]["exact"] is not best["approximate"]
    assert r["forecast"]["provider"] == "open-meteo" and r["forecast"]["stale"] is False
    words = " ".join(why["reasons"] + why["cautions"]).lower()
    assert not any(word in words for word in ("safe", "probab", "guarantee", "accident"))


def test_a_stale_forecast_is_said_to_be_stale_everywhere(open_meteo):
    registered = environment.register_open_meteo()
    registered._now, registered.ttl_s, registered.retry_s = (lambda: NOW), 0.0, 60.0
    open_meteo.visibility = lambda lat, lon, when: 400.0
    assert plan_json()["forecast"]["stale"] is False
    open_meteo.down = True
    r = plan_json()
    assert r["forecast"]["stale"] is True and any(w.startswith("STALE") for w in r["warnings"])
    assert "older" in r["recommendation"]["cautions"][0]
    assert {x["data_status"] for route in r["routes"] for x in route["fog_stretches"]} == {"stale"}


def test_nothing_is_recommended_by_an_outdated_forecast(open_meteo):
    """Fog that clears later: good advice from a current forecast, a guess from an old one."""
    registered = environment.register_open_meteo()
    registered._now, registered.ttl_s, registered.retry_s = (lambda: NOW), 0.0, 60.0
    open_meteo.visibility = lambda lat, lon, when: 150.0 if when < DEPART + timedelta(minutes=45) else 20_000.0
    b = request_body(latest_departure=(DEPART + timedelta(hours=2)).isoformat())
    b["preferences"] = {"exposure_weight": 5.0, "wait_weight": 0.01}
    ask_api = lambda: http().post("/api/v1/optimize-route", json=b).json()
    current = ask_api()
    assert current["recommended"] and current["recommendation"]["departure"]["later_is_better"]
    open_meteo.down = True
    old = ask_api()
    assert old["forecast"]["stale"] and old["routes"] and old["recommended"] is None
    assert old["departure_optimisation"]["status"] == "outdated_forecast"
    assert old["departure_optimisation"]["best"] is None and old["departure_optimisation"]["options"] == []
    assert {datetime.fromisoformat(r["departure"]) for r in old["routes"]} == {DEPART}  # as asked, not later
    assert not any(r["objective"]["rankable"] or "vs_recommended" in r for r in old["routes"])
    why = old["recommendation"]
    assert why["route"] is None and "out of date" in why["reasons"][0] and "departure" not in why
    open_meteo.down, registered.retry_s = False, 0.0
    registered._days.clear()
    assert ask_api()["recommended"]


def test_a_sleeping_computer_does_not_keep_its_forecast_fresh(forecast, monkeypatch):
    p = provider()
    ask(p, NOW)
    asleep = 13 * 3600  # the monotonic clock does not count this, the wall clock does
    monkeypatch.setattr(environment, "time", SimpleNamespace(time=lambda: time.time() + asleep, monotonic=time.monotonic))
    forecast.down = True
    assert ask(p, NOW).status == "unavailable" and len(forecast.calls) == 2


def test_synthetic_fog_is_marked_in_every_stretch():
    r = plan_json(exposure={"model": "synthetic", "patches": body()["exposure"]["patches"]})
    assert r["synthetic_exposure"] and r["forecast"] is None
    assert {x["data_status"] for route in r["routes"] for x in route["fog_stretches"]} == {"synthetic"}


def test_leaving_later_is_explained_with_its_gain(open_meteo):
    open_meteo.visibility = lambda lat, lon, when: 150.0 if when < DEPART + timedelta(minutes=45) else 20_000.0
    b = request_body(latest_departure=(DEPART + timedelta(hours=2)).isoformat())
    b["preferences"] = {"exposure_weight": 5.0, "wait_weight": 0.01}
    r = http().post("/api/v1/optimize-route", json=b).json()
    later = r["recommendation"]["departure"]
    assert later["later_is_better"] and later["wait_s"] > 0 and later["exposure_avoided"] > 0
    assert any("later has" in x for x in r["recommendation"]["reasons"])


def test_prewarming_loads_the_forecast_a_request_will_need(open_meteo, monkeypatch):
    monkeypatch.setenv("FOGROUTE_DEFAULT_EXPOSURE_MODEL", "open_meteo")
    b, c = request_body(), http()
    trip = {k: b[k] for k in ("origin", "destination")}
    assert c.post("/api/v1/routing/prewarm", json=trip).json()["forecast"] is None and not open_meteo.calls
    r = c.post("/api/v1/routing/prewarm", json={**trip, "departure_time": b["departure_time"]}).json()
    assert r["connected"] and r["forecast"]["stale"] is False and asked_once(open_meteo)
    assert c.post("/api/v1/optimize-route", json=b).json()["recommended"] and asked_once(open_meteo)
    bad = {**trip, "latest_departure": b["departure_time"]}
    assert c.post("/api/v1/routing/prewarm", json=bad).status_code == 422


def test_an_exhausted_allowance_is_said_with_its_end(open_meteo, monkeypatch):
    until = datetime(2026, 12, 20, 0, 1, tzinfo=timezone.utc)

    async def refuse(points, start, end):
        raise weather_api.ForecastUnavailable(weather_api.Problem("quota_exhausted", until.timestamp()))

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", refuse)
    r = plan_json()
    assert r["routes"] and r["recommended"] is None and r["coverage"]["forecast"]["status"] == "none"
    problem = r["forecast"]["problem"]
    assert problem["reason"] == "quota_exhausted" and datetime.fromisoformat(problem["retry_at"]) == until
    assert api.QUOTA_WARNING in r["warnings"] and r["forecast"]["model_run"] is None


def test_status_tells_what_is_left_of_the_allowance(open_meteo, monkeypatch):
    assert http().get("/api/v1/routing/status").json()["weather_calls"] is None  # synthetic by default here
    monkeypatch.setenv("FOGROUTE_DEFAULT_EXPOSURE_MODEL", "open_meteo")
    left = http().get("/api/v1/routing/status").json()["weather_calls"]
    assert left["used_today"] == 0 and left["budget_today"] == 8000 and left["resets_at"].endswith("00:00:00+00:00")
