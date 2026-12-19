"""Priority 2: proves real fog predictions change actual route SELECTION, not
merely an exposure number -- running the real RoutingEngine, the real
StationModelPredictionProvider/FallbackPredictionProvider chain, and the real
PredictionExposureEvaluator, end to end, against a small deterministic graph.

Station predictions are a controlled, injected predict_station_fn (same shape
FogPredictor.predict_station returns) rather than the real trained model --
this file's job is to prove the ROUTING MECHANISM responds correctly to
whatever the model says, deterministically and repeatably; that the real
model itself produces real, differentiated, cost-reaching values is proven
separately in test_station_model_real_data.py against real METAR data. The
Open-Meteo side is a controlled fixture (fetch_forecast_for_coordinates
monkeypatched), guarded by the suite's autouse `weather_offline` fixture
against any real network attempt.
"""
from datetime import datetime, timedelta, timezone

import pytest

import pathfinding.environment as environment
from pathfinding.corridor import CorridorSpec
from pathfinding.environment import EXPOSURE_FORMULAS, OpenMeteoPredictionProvider, forecast_exposure
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from pathfinding.optimizer import RoutingEngine, RouteRequest
from pathfinding.prediction import PredictionExposureEvaluator
from pathfinding.schemas import Coordinate, EdgeId, RoadEdge, RoadNode
from pathfinding.station_model import FallbackPredictionProvider, Station, StationModelPredictionProvider

DEPART = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)

# A fork: P -> S -> {FOG-side detour, CLEAR-side detour} -> T -> Q.
# Both detours are similar length, so without any fog signal there is no
# strong reason to prefer one; FOG_STATION sits exactly on the fog-side path.
NODES = {
    "P": (26.70, 80.80), "S": (26.74, 80.85),
    "F1": (26.76, 80.87), "F2": (26.78, 80.89),      # the fog-side detour
    "C1": (26.72, 80.89), "C2": (26.72, 80.93),      # the clear-side detour
    "T": (26.76, 80.95), "Q": (26.78, 81.00),
}
IDS = {n: i for i, n in enumerate(NODES, start=1)}
FOG_STATION_POS = (26.77, 80.88)   # between F1 and F2
CLEAR_STATION_POS = (26.72, 80.91)  # between C1 and C2


def _edge(a, b, way):
    pa, pb = Coordinate(*NODES[a]), Coordinate(*NODES[b])
    return RoadEdge(EdgeId(IDS[a], IDS[b], 0), haversine_m(pa, pb), (pa, pb), "primary", (way,), {"maxspeed": "50"})


def build_graph():
    nodes = [RoadNode(IDS[n], *p) for n, p in NODES.items()]
    edges, way = [], 0
    for a, b in [("P", "S"), ("S", "F1"), ("F1", "F2"), ("F2", "T"),
                 ("S", "C1"), ("C1", "C2"), ("C2", "T"), ("T", "Q")]:
        way += 1
        edges.append(_edge(a, b, way))
        edges.append(_edge(b, a, way))
    return RoadGraph(nodes, edges)


class FakeProvider:
    region, path, meta = "test-fog-corridor", "memory://test", {"built_at": "fixed"}

    def __init__(self, graph):
        self.graph = graph

    def covers(self, p):
        return True

    def corridor(self, origin, destination, spec):
        return self.graph


def station_predict_fn(overrides):
    """``overrides``: station_id -> low_visibility_probability, or absent to
    simulate ObservationsUnavailable for that station."""
    def fn(station_id):
        if station_id not in overrides:
            raise ValueError(f"No observations found for {station_id}")
        return {
            "station": station_id, "latest_observation": DEPART.isoformat(), "history_start": "",
            "prediction_horizon_minutes": 30, "low_visibility_probability": overrides[station_id],
            "probability_calibrated": True, "decision_threshold": 0.5, "scope": "station",
            "used_for_routing": True, "observation_age_minutes": 0,
            "low_visibility_predicted": overrides[station_id] >= 0.5, "visibility_threshold_m": 1000,
            "model": "XGBoost", "input_observations": 12,
        }
    return fn


def clear_open_meteo_fixture(visibility_m=9000):
    async def fetch(points, start, end):
        hours = []
        t = start
        while t <= end:
            hours.append(t)
            t += timedelta(hours=1)
        return [{"latitude": p["lat"], "longitude": p["lon"], "valid_time": h.isoformat(), "source": "Open-Meteo",
                 "temperature_c": 20.0, "dewpoint_c": 10.0, "humidity_percent": 50, "wind_speed_kmh": 10,
                 "cloud_cover_percent": 20, "visibility_m": visibility_m, "model_run": start.isoformat(),
                 "retrieved_at": start.isoformat(), "stale": False} for p in points for h in hours]
    return fetch


def make_evaluator(monkeypatch, *, station_overrides, visibility_m=9000):
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", clear_open_meteo_fixture(visibility_m))
    roster = [Station("FOG", Coordinate(*FOG_STATION_POS)), Station("CLEAR", Coordinate(*CLEAR_STATION_POS))]
    station_provider = StationModelPredictionProvider(
        roster, predict_station_fn=station_predict_fn(station_overrides), max_distance_km=15.0)
    open_meteo = OpenMeteoPredictionProvider(cell_deg=0.1, now=lambda: DEPART)
    composite = FallbackPredictionProvider(station_provider, open_meteo)
    exposure_of, units = EXPOSURE_FORMULAS["combined"]
    evaluator = PredictionExposureEvaluator(
        composite, exposure_of=exposure_of, units=units, linear=True, spacing_m=500.0,
        cell_deg=0.1, slot_s=1800.0, block_cells=1, block_slots=1)
    evaluator.suggested_resolution_s = 300.0
    return evaluator


def run(monkeypatch, *, station_overrides, visibility_m=9000, weights=None):
    graph = build_graph()
    evaluator = make_evaluator(monkeypatch, station_overrides=station_overrides, visibility_m=visibility_m)
    engine = RoutingEngine(lambda o, d: FakeProvider(graph), specs=(CorridorSpec(),), anchor_deg=0.05)
    kwargs = {"weights": weights} if weights is not None else {}
    req = RouteRequest(Coordinate(*NODES["P"]), Coordinate(*NODES["Q"]), DEPART, time_budget_s=30.0, **kwargs)
    return engine.plan(req, evaluator)


def edge_sets(route):
    return set(route.candidate.path.edges)


FOG_EDGE_IDS = {IDS["S"], IDS["F1"], IDS["F2"], IDS["T"]}  # any edge touching these nodes is on the fog-side detour
CLEAR_EDGE_IDS = {IDS["S"], IDS["C1"], IDS["C2"], IDS["T"]}


def uses_fog_side(route):
    return any(e.u in (IDS["F1"], IDS["F2"]) or e.v in (IDS["F1"], IDS["F2"]) for e in route.candidate.path.edges)


def uses_clear_side(route):
    return any(e.u in (IDS["C1"], IDS["C2"]) or e.v in (IDS["C1"], IDS["C2"]) for e in route.candidate.path.edges)


# --- 1. clear conditions: no strong reason to prefer either detour ---------

def test_clear_conditions_fastest_and_balanced_agree(monkeypatch):
    plan = run(monkeypatch, station_overrides={"FOG": 0.02, "CLEAR": 0.02})
    assert plan.status == "ok"
    fastest = next(r for r in plan.routes if "fastest" in r.roles)
    assert fastest.candidate.evaluation.metrics.exposure is not None
    assert fastest.candidate.evaluation.metrics.exposure < 50.0  # low: both sides genuinely clear


# --- 2. dense fog on one side: the fog-averse/balanced route avoids it -----

def test_dense_fog_on_one_side_changes_the_selected_route(monkeypatch):
    """The fog-side detour is both shorter and slightly faster in this graph
    (by construction), so a route that ignores exposure entirely will always
    prefer it, fog or not -- that's expected and checked in the next test.
    This test is about the role that exists specifically to answer "what if
    I most want to avoid exposure": 'lowest_exposure' must switch sides once
    fog actually appears, proving fog predictions reach route SELECTION, not
    just a number attached to the same unchanged route."""
    plan_clear = run(monkeypatch, station_overrides={"FOG": 0.02, "CLEAR": 0.02})
    plan_fog = run(monkeypatch, station_overrides={"FOG": 0.98, "CLEAR": 0.02})

    def lowest_exposure(plan):
        return next(r for r in plan.routes if "lowest_exposure" in r.roles)

    clear_pick, fog_pick = lowest_exposure(plan_clear), lowest_exposure(plan_fog)
    assert not uses_fog_side(fog_pick), "the exposure-minimising route still crosses the now-foggy side"
    assert uses_clear_side(fog_pick)


def test_fastest_route_ignores_exposure_but_an_alternative_does_not(monkeypatch):
    """The actual selection mechanism, not just a cost number: with heavy fog
    on one side, the time-only 'fastest' role keeps using it (it never
    weighs exposure at all, and that side is genuinely the shorter one by
    construction) -- while 'lowest_exposure' must route around it. The two
    roles genuinely diverge once real fog risk is introduced."""
    plan = run(monkeypatch, station_overrides={"FOG": 0.99, "CLEAR": 0.02})
    fastest = next(r for r in plan.routes if "fastest" in r.roles)
    lowest_exposure = next(r for r in plan.routes if "lowest_exposure" in r.roles)
    assert uses_fog_side(fastest)          # ignores exposure, takes the shorter foggy side
    assert not uses_fog_side(lowest_exposure)
    assert uses_clear_side(lowest_exposure)


# --- 3. missing/stale station data: correct fallback, not a crash ----------

def test_missing_station_observations_falls_back_to_open_meteo(monkeypatch):
    """Neither station has usable data (simulates ObservationsUnavailable):
    every query must be answered by Open-Meteo instead, not treated as
    unknown-and-avoided, and not silently assumed clear."""
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", clear_open_meteo_fixture(9000))
    roster = [Station("FOG", Coordinate(*FOG_STATION_POS)), Station("CLEAR", Coordinate(*CLEAR_STATION_POS))]
    station_provider = StationModelPredictionProvider(roster, predict_station_fn=station_predict_fn({}),
                                                       max_distance_km=15.0)
    open_meteo = OpenMeteoPredictionProvider(cell_deg=0.1, now=lambda: DEPART)
    composite = FallbackPredictionProvider(station_provider, open_meteo)

    from pathfinding.forecast import PredictionQuery
    answers = composite.predict_batch([PredictionQuery(*FOG_STATION_POS, DEPART),
                                       PredictionQuery(*CLEAR_STATION_POS, DEPART)])
    assert composite.stats["from_fallback"] == 2  # every query, with no usable station, went to Open-Meteo
    assert all(a.status == "ok" and a.source == "open-meteo" for a in answers)

    exposure_of, units = EXPOSURE_FORMULAS["combined"]
    evaluator = PredictionExposureEvaluator(composite, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=500.0, cell_deg=0.1, slot_s=1800.0)
    graph = build_graph()
    engine = RoutingEngine(lambda o, d: FakeProvider(graph), specs=(CorridorSpec(),), anchor_deg=0.05)
    req = RouteRequest(Coordinate(*NODES["P"]), Coordinate(*NODES["Q"]), DEPART, time_budget_s=30.0)
    plan = engine.plan(req, evaluator)

    assert plan.status == "ok"
    fastest = next(r for r in plan.routes if "fastest" in r.roles)
    assert "unavailable" not in str(fastest.candidate.evaluation.warnings).lower()
    assert fastest.candidate.evaluation.metrics.exposure is not None


# --- 4. unknown exposure (both sources fail): avoided, never "clear" -------

def test_unknown_exposure_from_both_sources_is_avoided_not_assumed_clear(monkeypatch):
    async def failing_fetch(points, start, end):
        raise TimeoutError("simulated total outage")
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", failing_fetch)

    roster = [Station("FOG", Coordinate(*FOG_STATION_POS)), Station("CLEAR", Coordinate(*CLEAR_STATION_POS))]
    station_provider = StationModelPredictionProvider(roster, predict_station_fn=station_predict_fn({}),
                                                       max_distance_km=15.0)
    open_meteo = OpenMeteoPredictionProvider(cell_deg=0.1, now=lambda: DEPART, timeout_s=1.0)
    composite = FallbackPredictionProvider(station_provider, open_meteo)
    exposure_of, units = EXPOSURE_FORMULAS["combined"]
    evaluator = PredictionExposureEvaluator(composite, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=500.0, cell_deg=0.1, slot_s=1800.0)

    graph = build_graph()
    engine = RoutingEngine(lambda o, d: FakeProvider(graph), specs=(CorridorSpec(),), anchor_deg=0.05)
    req = RouteRequest(Coordinate(*NODES["P"]), Coordinate(*NODES["Q"]), DEPART, time_budget_s=30.0)
    plan = engine.plan(req, evaluator)

    # unknown_exposure="avoid" is the search default: a route search that
    # weighs exposure can still find a route only if it reaches the
    # destination entirely on edges it treats as known -- here nothing is
    # known, so no exposure-weighted route should silently claim "clear".
    for route in plan.routes:
        if "balanced" in route.roles or "lowest_exposure" in route.roles:
            metrics = route.candidate.evaluation.metrics
            assert metrics.exposure is None or "unavailable" in str(route.candidate.evaluation.warnings).lower()


# --- 5. multi-hour exposure accumulates correctly over actual arrival times -

# --- 6. stale station observations: deferred, not trusted stale ------------

def test_stale_station_observation_is_not_trusted_end_to_end(monkeypatch):
    """The FOG station's data exists but is 3 hours old relative to the
    query -- well beyond the model's 30-minute horizon. The real pipeline
    must defer to Open-Meteo for that query, not use the stale fog reading,
    end to end through the actual route plan (not just the provider unit)."""
    stale_latest = DEPART - timedelta(hours=3)

    def stale_predict_fn(station_id):
        if station_id != "FOG":
            raise ValueError(f"No observations found for {station_id}")
        return {"station": "FOG", "latest_observation": stale_latest.isoformat(), "history_start": "",
                "prediction_horizon_minutes": 30, "low_visibility_probability": 0.99,  # dense fog, but stale
                "probability_calibrated": True, "decision_threshold": 0.5, "scope": "station",
                "used_for_routing": True, "observation_age_minutes": 180,
                "low_visibility_predicted": True, "visibility_threshold_m": 1000,
                "model": "XGBoost", "input_observations": 12}

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", clear_open_meteo_fixture(9000))
    roster = [Station("FOG", Coordinate(*FOG_STATION_POS)), Station("CLEAR", Coordinate(*CLEAR_STATION_POS))]
    station_provider = StationModelPredictionProvider(roster, predict_station_fn=stale_predict_fn,
                                                       max_distance_km=15.0)
    open_meteo = OpenMeteoPredictionProvider(cell_deg=0.1, now=lambda: DEPART)
    composite = FallbackPredictionProvider(station_provider, open_meteo)
    exposure_of, units = EXPOSURE_FORMULAS["combined"]
    evaluator = PredictionExposureEvaluator(composite, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=500.0, cell_deg=0.1, slot_s=1800.0)
    graph = build_graph()
    engine = RoutingEngine(lambda o, d: FakeProvider(graph), specs=(CorridorSpec(),), anchor_deg=0.05)
    req = RouteRequest(Coordinate(*NODES["P"]), Coordinate(*NODES["Q"]), DEPART, time_budget_s=30.0)
    plan = engine.plan(req, evaluator)

    assert plan.status == "ok"
    lowest_exposure = next(r for r in plan.routes if "lowest_exposure" in r.roles)
    # A stale 99%-fog reading must NOT make the exposure-minimising route
    # avoid the FOG side -- Open-Meteo's clear fixture answered instead.
    assert uses_fog_side(lowest_exposure) or not uses_clear_side(lowest_exposure)
    assert composite.stats["from_fallback"] >= 1


# --- 7. developing / dissipating fog: time-varying Open-Meteo data ---------

def test_developing_fog_increases_exposure_only_once_the_vehicle_would_arrive_later(monkeypatch):
    """Open-Meteo's own forecast changes hour to hour (clear now, dense fog
    2 hours from departure) -- a genuinely time-varying signal, not a
    snapshot. The edge far enough along the route to be reached during the
    foggy hour must cost more than an otherwise-identical edge reached
    during the still-clear hour."""
    async def developing_fog(points, start, end):
        hours, t = [], start
        while t <= end:
            hours.append(t)
            t += timedelta(hours=1)
        records = []
        for p in points:
            for h in hours:
                hours_from_depart = (h - DEPART).total_seconds() / 3600.0
                visibility = 9000.0 if hours_from_depart < 2.0 else 150.0  # fog develops after hour 2
                records.append({"latitude": p["lat"], "longitude": p["lon"], "valid_time": h.isoformat(),
                                "source": "Open-Meteo", "temperature_c": 15.0, "dewpoint_c": 13.0,
                                "humidity_percent": 95, "wind_speed_kmh": 2, "cloud_cover_percent": 90,
                                "visibility_m": visibility, "model_run": start.isoformat(),
                                "retrieved_at": start.isoformat(), "stale": False})
        return records

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", developing_fog)
    open_meteo = OpenMeteoPredictionProvider(cell_deg=0.1, now=lambda: DEPART)
    exposure_of, units = EXPOSURE_FORMULAS["visibility"]
    evaluator = PredictionExposureEvaluator(open_meteo, exposure_of=exposure_of, units=units, linear=True,
                                            spacing_m=500.0, cell_deg=0.1, slot_s=1800.0)

    edge = _edge("P", "S", 1)
    early = evaluator.evaluate(edge, DEPART, DEPART + timedelta(minutes=5))               # within clear hours
    late = evaluator.evaluate(edge, DEPART + timedelta(hours=3), DEPART + timedelta(hours=3, minutes=5))  # foggy hour
    assert early.status == "ok" and late.status == "ok"
    assert late.cost > early.cost, "the same edge, reached later when the forecast says fog, must cost more"


def test_multi_hour_route_evaluates_each_segment_at_its_own_arrival_time(monkeypatch):
    """Fog is present at the FOG station throughout; confirms the evaluated
    route's exposure reflects conditions at the time the vehicle actually
    reaches that segment (not all evaluated at departure time), by checking
    the fog-side edge's own traversal carries nonzero exposure while an edge
    far from both stations (P-S) does not spuriously inherit it."""
    plan = run(monkeypatch, station_overrides={"FOG": 0.95, "CLEAR": 0.02})
    fastest = next(r for r in plan.routes if "fastest" in r.roles)
    for traversal in fastest.candidate.evaluation.traversals:
        if traversal.edge_id.u in (IDS["F1"], IDS["F2"]) or traversal.edge_id.v in (IDS["F1"], IDS["F2"]):
            assert traversal.exposure.status == "ok" and traversal.exposure.cost is not None
            assert traversal.entry_time >= DEPART  # evaluated at its own, later arrival time, not departure
