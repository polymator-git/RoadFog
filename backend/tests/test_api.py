"""P7: routing API, engine orchestration, graph cache and the prediction adapter."""

from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pathfinding import api
from pathfinding.corridor import CorridorSpec, CoverageError
from pathfinding.costs import ObjectiveWeights
from pathfinding.evaluation import evaluate_route
from pathfinding.forecast import FogZone, PredictionQuery, SyntheticFogExposure
from pathfinding.optimizer import GraphCache, RouteRequest, RoutingEngine
from pathfinding.prediction import MockFogProvider, PredictionExposureEvaluator
from pathfinding.schemas import Coordinate
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from test_static_search import random_graph
from test_time_dependent import CAR, DEPART, FORK, FORK_DESTINATION, FORK_ORIGIN, FREE, at, fork_graph


class FakeProvider:
    """A GraphProvider serving one in-memory graph; counts corridor loads."""

    region = "test-region"
    path = "memory://test"
    meta = {"built_at": "fixed"}

    def __init__(self, graph_factory=fork_graph, bounds=((27.9, 76.9), (28.1, 77.1))):
        self.graph_factory, self.bounds, self.loads = graph_factory, bounds, 0

    def covers(self, p):
        (a, b), (c, d) = self.bounds
        return a <= p.lat <= c and b <= p.lon <= d

    def corridor(self, origin, destination, spec):
        if not (self.covers(origin) and self.covers(destination)):
            raise CoverageError("outside test region")
        self.loads += 1
        g = self.graph_factory()
        g.metadata.update(source="test", region=self.region, corridor=spec.as_dict())
        return g


def engine(provider=None):
    provider = provider or FakeProvider()
    e = RoutingEngine(lambda o, d: provider, specs=(CorridorSpec(),), anchor_deg=0.001)
    e.region_timezones = {"test-region": "Asia/Kolkata"}
    return e, provider


FOG_PATCH = {"lat": 28.0, "lon": 77.017, "radius_m": 400, "intensity": 1.0, "end": at(1200).isoformat()}


def client(e):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[api.get_engine] = lambda: e
    return TestClient(app)


def body(**kw):
    out = {"origin": {"lat": FORK_ORIGIN.lat, "lon": FORK_ORIGIN.lon},
           "destination": {"lat": FORK_DESTINATION.lat, "lon": FORK_DESTINATION.lon},
           "departure_time": DEPART.isoformat(),
           "exposure": {"patches": [FOG_PATCH]},
           "options": {"time_resolution_s": 0, "include_segments": True}}
    out.update(kw)
    return out


# --- HTTP ---

def test_optimize_route_single_departure():
    e, _ = engine()
    r = client(e).post("/api/v1/optimize-route", json=body())
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "ok" and data["api_version"] == "1"
    assert data["timezone"] == "Asia/Kolkata" and data["departure"].endswith("+05:30")
    roles = [x for route in data["routes"] for x in route["roles"]]
    assert "fastest" in roles and "lowest_exposure" in roles
    fastest = next(x for x in data["routes"] if "fastest" in x["roles"])
    assert "vs_fastest" not in fastest
    for route in data["routes"]:
        assert route["valid"] and route["geometry"] and len(route["segments"]) == route["edges"]
        assert route["segments"][0]["geometry_start"] == 0
        starts = [s["geometry_start"] for s in route["segments"]]
        assert starts == sorted(starts) and starts[-1] < len(route["geometry"])
        assert route["exposure"]["status"] == "ok"
    assert data["recommended"] in {x["id"] for x in data["routes"]}
    assert data["provenance"]["exposure"]["synthetic"] is True
    assert any("SYNTHETIC" in w for w in data["warnings"])
    assert "not a probability" in data["disclaimer"]
    assert data["departure_optimisation"] is None


def test_optimize_route_with_window_reports_leave_now():
    e, _ = engine()
    b = body(latest_departure=(DEPART + timedelta(hours=1)).isoformat(),
             preferences={"wait_weight": 0.1, "max_extra_ratio": 0.1})
    b["options"].update(departure_step_minutes=10, departure_refine_minutes=1)
    r = client(e).post("/api/v1/optimize-route", json=b)
    assert r.status_code == 200, r.text
    data = r.json()
    dep = data["departure_optimisation"]
    assert dep["optimised"] and dep["best"]["wait_s"] > 0 and dep["best"]["exposure"] == 0
    assert dep["leave_now"]["exposure"] > 0
    leave_now = [x for x in data["routes"] if x["roles"] == ["leave_now"]]
    assert len(leave_now) == 1 and leave_now[0]["wait_s"] == 0
    chosen = next(x for x in data["routes"] if x["id"] == data["recommended"])
    assert chosen["wait_s"] > 0 and chosen["objective"]["value"] < leave_now[0]["objective"]["value"]


def test_mock_provider_model_matches_synthetic_choice():
    e, _ = engine()
    b = body(exposure={"model": "mock_provider", "patches": [FOG_PATCH]})
    data = client(e).post("/api/v1/optimize-route", json=b).json()
    assert data["status"] == "ok"
    assert data["provenance"]["exposure"]["source"].startswith("prediction:mock-fog-provider")


def test_mock_provider_departure_off_slot_boundary_keeps_exposure_known():
    """A departure inside a 15-min slot must not query the forecast before it begins."""
    e, _ = engine()
    depart = DEPART + timedelta(seconds=450)
    patch = dict(FOG_PATCH, end=(depart + timedelta(seconds=1200)).isoformat())
    b = body(departure_time=depart.isoformat(), exposure={"model": "mock_provider", "patches": [patch]})
    data = client(e).post("/api/v1/optimize-route", json=b).json()
    assert data["status"] == "ok" and data["recommended"] is not None
    assert all(r["exposure"]["status"] == "ok" for r in data["routes"])


@pytest.mark.parametrize("change, fragment", [
    ({"origin": {"lat": 91, "lon": 0}}, "origin"),
    ({"departure_time": "2026-12-20T00:30:00"}, "timezone"),
    ({"latest_departure": (DEPART - timedelta(hours=1)).isoformat()}, "before"),
    ({"latest_departure": (DEPART + timedelta(hours=30)).isoformat()}, "24 h"),
    ({"timezone": "Mars/Base"}, "timezone"),
    ({"preferences": {"time_weight": 0, "exposure_weight": 0}}, "weight"),
    ({"preferences": {"max_extra_ratio": None}}, "detour"),
    ({"options": {"time_budget_s": 1000}}, "time_budget_s"),
])
def test_validation_errors(change, fragment):
    e, _ = engine()
    r = client(e).post("/api/v1/optimize-route", json=body(**change))
    assert r.status_code == 422
    assert fragment.lower() in r.text.lower()


def test_unknown_model_and_coverage_errors():
    e, _ = engine()
    c = client(e)
    r = c.post("/api/v1/optimize-route", json=body(exposure={"model": "nope"}))
    assert r.status_code == 422 and "unknown exposure model" in r.text
    r = c.post("/api/v1/optimize-route", json=body(destination={"lat": 30.0, "lon": 77.0}))
    assert r.status_code == 422 and "outside_coverage" in r.text


def test_no_route_is_structured():
    e, _ = engine(FakeProvider(lambda: random_graph(3, size=4), bounds=((27.0, 76.0), (29.0, 78.0))))
    far = body(origin={"lat": 28.0, "lon": 77.0}, destination={"lat": 28.0, "lon": 77.5})
    r = client(e).post("/api/v1/optimize-route", json=far)
    assert r.status_code == 200 and r.json()["status"] == "destination_snap_failed" and r.json()["routes"] == []
    assert r.json()["coverage"]["roads"]["status"] == "destination_snap_failed"


def islands(piece, keep=lambda node: True):
    """A road grid whose stretches are on the network ``piece(node, node)`` says."""
    plain = random_graph(3, size=7)

    class Islands(RoadGraph):
        def piece_of(self, edge_id):
            return piece(self.nodes[edge_id.u], self.nodes[edge_id.v])

    g = Islands(plain.nodes.values(), [e for e in plain.edges.values()
                                       if keep(plain.nodes[e.id.u]) and keep(plain.nodes[e.id.v])])
    corners = sorted((n.lon + n.lat, n.lat, n.lon) for n in plain.nodes.values())
    (_, a, b), (_, c, d) = corners[0], corners[-1]
    return g, body(origin={"lat": a, "lon": b}, destination={"lat": c, "lon": d})


def test_places_on_separate_networks_are_told_apart_without_widening_the_search():
    g, trip = islands(lambda a, b: int(a.lon > 77.015), keep=lambda n: not 77.008 < n.lon < 77.022)
    provider = FakeProvider(lambda: g)
    e = RoutingEngine(lambda o, d: provider, anchor_deg=0.001)  # free to widen the corridor twice
    r = client(e).post("/api/v1/optimize-route", json=trip).json()
    assert r["status"] == "no_road_connection" and r["routes"] == [] and provider.loads == 1
    assert r["warnings"][0].startswith("no road joins these places")
    assert r["coverage"]["roads"]["status"] == "no_road_connection"


@pytest.mark.parametrize("end", ["start", "destination"])
def test_an_enclosed_place_is_reached_from_the_nearest_road_that_connects(end):
    """Such as a palace whose paths join no street: a route to its edge, and a word about it."""
    plain, trip = islands(lambda a, b: 0)
    place = trip["origin" if end == "start" else "destination"]
    g, _ = islands(lambda a, b: int((place["lat"], place["lon"]) in ((a.lat, a.lon), (b.lat, b.lon))))
    e, _ = engine(FakeProvider(lambda: g))
    r = client(e).post("/api/v1/optimize-route", json=trip).json()
    assert r["status"] == "ok" and r["routes"]
    assert any(w.startswith(f"the roads nearest to the {end} do not join") for w in r["warnings"])
    line = r["routes"][0]["geometry"]
    reached = line[0] if end == "start" else line[-1]
    gap = haversine_m(Coordinate(**place), Coordinate(*reached))
    assert 100 < gap <= 1000


def test_status_endpoint():
    e, _ = engine()
    data = client(e).get("/api/v1/routing/status").json()
    assert "synthetic" in data["exposure_models"] and data["graph_cache"]["capacity"] == 4


def test_existing_endpoints_still_registered():
    import main
    paths = {getattr(r, "path", None) for r in main.app.routes}
    assert {"/api/fog-map", "/api/fog-grid", "/api/routes", "/api/route-fog"} <= paths


# --- engine and cache ---

def test_graph_cache_reuses_corridors():
    e, provider = engine()
    fog = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(1200))])
    request = RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART, time_resolution_s=0)
    first = e.plan(request, fog)
    second = e.plan(request, fog)
    assert first.status == second.status == "ok"
    assert provider.loads == 1 and first.graph_info["cache_hit"] is False and second.graph_info["cache_hit"]
    assert [r.candidate.path.edges for r in first.routes] == [r.candidate.path.edges for r in second.routes]


def test_graph_cache_lru():
    cache = GraphCache(2)
    for key in "abca":
        cache.get(key, lambda: object())
    assert list(cache._graphs) == ["c", "a"] and cache.misses == 4


def test_engine_routes_are_verified_and_scored_consistently():
    e, _ = engine()
    fog = SyntheticFogExposure([FogZone(Coordinate(28.0, 77.017), 400.0, 1.0, None, at(1200))])
    request = RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART, latest_departure=DEPART + timedelta(hours=1),
                           wait_weight=0.1, time_resolution_s=0, departure_step_s=600, departure_refine_s=60)
    plan = e.plan(request, fog)
    assert plan.status == "ok" and plan.departure > DEPART
    for r in plan.routes:
        replay = evaluate_route(plan.graph, r.candidate.path, r.departure, FREE, fog, policy=CAR)
        assert replay.problems == ()
        assert replay.metrics.exposure == pytest.approx(r.candidate.metrics.exposure)
        assert r.candidate.metrics.wait_s == r.wait_s
    assert plan.routes[-1].roles == ("leave_now",)


def test_request_validation():
    with pytest.raises(ValueError):
        RouteRequest(FORK_ORIGIN, FORK_ORIGIN, DEPART)
    with pytest.raises(ValueError):
        RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART, latest_departure=DEPART + timedelta(hours=25))
    with pytest.raises(ValueError):
        RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART.replace(tzinfo=None))


# --- prediction adapter ---

def provider(**kw):
    patch = (Coordinate(28.0, 77.017), 400.0, 0.8, None, at(1200))
    return MockFogProvider([patch], DEPART - timedelta(hours=1), **kw)


def test_prediction_evaluator_batches_and_caches():
    p = provider()
    ev = PredictionExposureEvaluator(p, spacing_m=100, cell_deg=0.001, slot_s=300, block_cells=4, block_slots=4)
    graph = fork_graph()
    edge = next(e for e in graph.edges.values() if e.id.u == 1 and e.id.v == 2)  # P->S, clear
    est = ev.evaluate(edge, DEPART, at(60))
    assert est.status == "ok" and est.cost == 0
    batches = p.batches
    assert batches >= 1 and p.queries == ev.stats["queries"]
    again = ev.evaluate(edge, DEPART, at(60))
    assert again.cost == est.cost and p.batches == batches  # cached
    assert ev.stats["hits"] > 0


def test_prediction_evaluator_fog_and_unknowns():
    graph = fork_graph()
    xt = next(e for e in graph.edges.values() if e.id.u == 4 and e.id.v == 5)  # X->T, fogged until 1200 s
    ev = PredictionExposureEvaluator(provider(), spacing_m=100, cell_deg=0.001, slot_s=60)
    foggy = ev.evaluate(xt, at(100), at(200))
    assert foggy.status == "ok" and foggy.cost > 0
    assert ev.evaluate(xt, at(1300), at(1400)).cost == 0
    late = PredictionExposureEvaluator(provider(lead=timedelta(hours=1)))
    assert late.evaluate(xt, at(3 * 3600), at(3 * 3600 + 60)).status == "outside_horizon"
    gap = PredictionExposureEvaluator(provider(gaps=[(Coordinate(28.0, 77.015), 500.0)]), cell_deg=0.001)
    assert gap.evaluate(xt, at(100), at(200)).status == "unavailable"

    class Broken:
        def predict_batch(self, queries):
            raise RuntimeError("model down")
    assert PredictionExposureEvaluator(Broken()).evaluate(xt, at(100), at(200)).status == "unavailable"


def test_prediction_prefetch_avoids_misses():
    p = provider()
    ev = PredictionExposureEvaluator(p, spacing_m=100, cell_deg=0.001, slot_s=300)
    graph = fork_graph()
    points = [pt for e in graph.edges.values() for pt in e.geometry]
    # Midpoints fall in cells between nodes too; prefetch a fine set of points.
    fine = [Coordinate(28.0, 76.99 + i * 0.0005) for i in range(80)] + points
    assert ev.prefetch(fine, DEPART, at(900)) > 0
    batches = p.batches
    for e in graph.edges.values():
        if abs(e.geometry[0].lat - 28.0) < 1e-9 and abs(e.geometry[-1].lat - 28.0) < 1e-9:
            ev.evaluate(e, DEPART, at(120))
    assert p.batches == batches


def test_mock_provider_contract():
    p = provider()
    out = p.predict_batch([PredictionQuery(28.0, 77.017, at(10)), PredictionQuery(28.0, 77.017, at(5000)),
                           PredictionQuery(28.0, 77.017, DEPART - timedelta(hours=2))])
    assert out[0].probability == 0.8 and out[1].probability == 0 and out[2].status == "outside_horizon"
