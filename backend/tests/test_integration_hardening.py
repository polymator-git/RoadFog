"""Integration hardening: plan slots and cancellation, path-free responses,
configurable CORS, and synthetic exposure that can never pass as a forecast."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from pathfinding import api
from pathfinding.costs import ObjectiveWeights, ReferenceScales
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure, FogPrediction
from pathfinding.optimizer import PlanCancelled, RouteRequest
from pathfinding.prediction import MockFogProvider, PredictionExposureEvaluator
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.search.context import SearchContext
from pathfinding.search.time_dependent import search_route
from pathfinding.storage import StorageUnavailableError
from pathfinding.travel_time import FreeFlowTravelTime
from test_api import body, client, engine
from test_time_dependent import DEPART, FORK_DESTINATION, FORK_ORIGIN, fork_graph


def wait_until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class BlockingEngine:
    """Stands in for RoutingEngine: ``plan`` runs until released (or cancelled)."""

    def __init__(self, cooperative: bool):
        self.cooperative = cooperative
        self.release = threading.Event()
        self.started = self.finished = 0
        self.saw_cancel = False

    def plan(self, request, exposure, *, cancel=None):
        self.started += 1
        try:
            while not self.release.is_set():
                if self.cooperative and cancel is not None and cancel.is_set():
                    self.saw_cancel = True
                    raise PlanCancelled("cancelled")
                time.sleep(0.01)
            raise PlanCancelled("released")
        finally:
            self.finished += 1


@pytest.fixture
def one_slot(monkeypatch):
    slots = api.PlanSlots(1)
    monkeypatch.setattr(api, "_slots", slots)
    monkeypatch.setattr(api, "GRACE_S", 0.0)
    return slots


def fast_body():
    b = body()
    b["options"]["time_budget_s"] = 1
    return b


# --- slots and cancellation ---

def test_timed_out_plan_keeps_its_slot_until_it_really_stops(one_slot):
    blocking = BlockingEngine(cooperative=False)
    c = client(blocking)
    r = c.post("/api/v1/optimize-route", json=fast_body())
    assert r.status_code == 504 and r.json()["detail"]["code"] == "timeout"
    # The abandoned computation is still running: it must still hold the slot.
    assert one_slot.snapshot()["running"] == 1 and blocking.finished == 0
    # A second request cannot start alongside it; it times out while queued and never runs.
    r = c.post("/api/v1/optimize-route", json=fast_body())
    assert r.status_code == 504 and blocking.started == 1
    blocking.release.set()
    assert wait_until(lambda: one_slot.snapshot()["running"] == 0)
    assert blocking.started == 1 and one_slot.snapshot()["waiting"] == 0


def test_timeout_cancels_a_cooperative_plan(one_slot):
    blocking = BlockingEngine(cooperative=True)
    r = client(blocking).post("/api/v1/optimize-route", json=fast_body())
    assert r.status_code == 504
    assert wait_until(lambda: blocking.finished == 1)
    assert blocking.saw_cancel and one_slot.snapshot()["running"] == 0


def test_slots_bound_concurrency(one_slot):
    seen, active, lock = [], [0], threading.Lock()

    def work(cancel):
        with lock:
            active[0] += 1
            seen.append(active[0])
        time.sleep(0.05)
        with lock:
            active[0] -= 1

    threads = [threading.Thread(target=api._in_slot, args=(work, threading.Event())) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert max(seen) == 1 and len(seen) == 5


def test_cancelled_waiter_never_runs(one_slot):
    cancel = threading.Event()
    cancel.set()
    one_slot.running = 1  # occupied
    with pytest.raises(PlanCancelled):
        api._in_slot(lambda c: pytest.fail("must not run"), cancel)
    assert one_slot.snapshot() == {"running": 1, "waiting": 0, "capacity": 1}


def test_engine_plan_honours_cancel():
    e, _ = engine()
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(PlanCancelled):
        e.plan(RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART, time_resolution_s=0), ClearExposure(),
               cancel=cancel)


def test_search_stops_when_cancelled():
    context = SearchContext(fork_graph(), FeasibilityPolicy(), FreeFlowTravelTime(), ClearExposure(), DEPART,
                            FORK_ORIGIN, FORK_DESTINATION)
    context.cancel = threading.Event()
    context.cancel.set()
    derived = context.for_departure(DEPART)
    assert derived.cancelled()  # shared with derived contexts
    route = search_route(context, ObjectiveWeights(time=1.0), ReferenceScales(1.0, 1.0, 1.0), time_resolution_s=0)
    assert route.stats.truncated and route.path.status != "ok"


# --- no server paths in responses ---

SECRET = "private-mount-7f3a"


def registry_engine(monkeypatch, tmp_path, exists: bool):
    root = tmp_path / SECRET / "FogRoute"
    if exists:
        (root / "stores").mkdir(parents=True)
    monkeypatch.setenv("FOGROUTE_DATA_DIR", str(root))
    monkeypatch.setenv("FOGROUTE_CACHE_DIR", str(tmp_path / SECRET / "cache"))
    e, _ = engine()
    e.registry = RegionRegistry(load_regions())
    return e, root


@pytest.mark.parametrize("exists", [True, False])
def test_status_has_no_paths(monkeypatch, tmp_path, exists):
    e, _ = registry_engine(monkeypatch, tmp_path, exists)
    r = client(e).get("/api/v1/routing/status")
    assert r.status_code == 200 and SECRET not in r.text and str(tmp_path) not in r.text
    data = r.json()
    assert data["storage"]["available"] is exists
    assert data["storage_error"] == (None if exists else "storage_unavailable")
    assert data["plans"]["capacity"] >= 1


def test_storage_and_coverage_errors_have_no_paths(monkeypatch, tmp_path):
    from pathfinding.corridor import CoverageError
    e, root = registry_engine(monkeypatch, tmp_path, exists=True)

    def gone(o, d):
        raise StorageUnavailableError(f"{root} does not exist; is the drive mounted?")
    e.select_provider = gone
    r = client(e).post("/api/v1/optimize-route", json=body())
    assert r.status_code == 503 and r.json()["detail"]["code"] == "storage_unavailable" and SECRET not in r.text

    def outside(o, d):
        raise CoverageError(f"no store in {root / 'stores'} covers it")
    e.select_provider = outside
    r = client(e).post("/api/v1/optimize-route", json=body())
    assert r.status_code == 422 and r.json()["detail"]["code"] == "outside_coverage" and SECRET not in r.text
    assert "<data>" in r.json()["detail"]["message"]


# --- CORS ---

def test_cors_origins_from_environment():
    import main
    assert main.cors_origins({}) == list(main.DEFAULT_CORS_ORIGINS)
    assert main.cors_origins({"FOGROUTE_CORS_ORIGINS": " https://a.example/, https://b.example ,"}) == [
        "https://a.example", "https://b.example"]


def test_app_uses_configured_cors(monkeypatch):
    import importlib

    import main
    monkeypatch.setenv("FOGROUTE_CORS_ORIGINS", "https://demo.example")
    try:
        app = importlib.reload(main).app
        c = TestClient(app)
        ok = c.options("/api/v1/optimize-route", headers={"Origin": "https://demo.example",
                                                          "Access-Control-Request-Method": "POST"})
        assert ok.headers.get("access-control-allow-origin") == "https://demo.example"
        bad = c.options("/api/v1/optimize-route", headers={"Origin": "http://localhost:5173",
                                                           "Access-Control-Request-Method": "POST"})
        assert "access-control-allow-origin" not in bad.headers
    finally:
        monkeypatch.delenv("FOGROUTE_CORS_ORIGINS")
        importlib.reload(main)


# --- synthetic exposure is always flagged ---

def flags(data):
    return (data["synthetic_exposure"], data["provenance"]["exposure"]["synthetic"],
            {r["exposure"]["synthetic"] for r in data["routes"]}, api.SYNTHETIC_WARNING in data["warnings"])


def test_synthetic_default_is_flagged_everywhere():
    b = body()
    del b["exposure"]["patches"]
    data = client(engine()[0]).post("/api/v1/optimize-route", json=b).json()
    assert data["provenance"]["exposure"]["model"] == "synthetic"
    assert flags(data) == (True, True, {True}, True)


def test_mock_registered_as_real_is_still_flagged(monkeypatch):
    def disguised(spec, start):
        return PredictionExposureEvaluator(MockFogProvider([], DEPART, ))
    monkeypatch.setitem(api.EXPOSURE_MODELS, "fog_real", (disguised, False))
    b = body(exposure={"model": "fog_real"})
    data = client(engine()[0]).post("/api/v1/optimize-route", json=b).json()
    assert data["status"] == "ok" and flags(data) == (True, True, {True}, True)


class RealProvider:
    source, version = "test-model", "1"

    def predict_batch(self, queries):
        return [FogPrediction(q.time, self.source, probability=0.0) for q in queries]


def test_real_model_is_not_flagged(monkeypatch):
    monkeypatch.setitem(api.EXPOSURE_MODELS, "fog_real",
                        (lambda spec, start: PredictionExposureEvaluator(RealProvider()), False))
    data = client(engine()[0]).post("/api/v1/optimize-route", json=body(exposure={"model": "fog_real"})).json()
    assert data["status"] == "ok" and flags(data) == (False, False, {False}, False)


def test_product_defaults_are_the_real_forecast_and_no_synthetic(monkeypatch):
    monkeypatch.delenv("FOGROUTE_DEFAULT_EXPOSURE_MODEL")
    monkeypatch.delenv("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE")
    assert api.default_exposure_model() == "open_meteo" and api.synthetic_allowed() is False
    r = client(engine()[0]).post("/api/v1/optimize-route", json=body(exposure={"model": "synthetic"}))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "synthetic_exposure_disabled"


def test_default_model_from_environment(monkeypatch):
    monkeypatch.setitem(api.EXPOSURE_MODELS, "fog_real",
                        (lambda spec, start: PredictionExposureEvaluator(RealProvider()), False))
    monkeypatch.setenv("FOGROUTE_DEFAULT_EXPOSURE_MODEL", "fog_real")
    data = client(engine()[0]).post("/api/v1/optimize-route", json=body(exposure={})).json()
    assert data["provenance"]["exposure"]["model"] == "fog_real" and data["synthetic_exposure"] is False


@pytest.mark.parametrize("model", ["synthetic", "mock_provider", "fog_real"])
def test_synthetic_can_be_disabled(monkeypatch, model):
    monkeypatch.setitem(api.EXPOSURE_MODELS, "fog_real",
                        (lambda spec, start: PredictionExposureEvaluator(MockFogProvider([], DEPART)), False))
    monkeypatch.setenv("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE", "0")
    r = client(engine()[0]).post("/api/v1/optimize-route", json=body(exposure={"model": model}))
    assert r.status_code == 422 and r.json()["detail"]["code"] == "synthetic_exposure_disabled"
    status = client(engine()[0]).get("/api/v1/routing/status").json()
    assert status["synthetic_exposure_allowed"] is False
    assert {"synthetic", "mock_provider"} <= set(status["synthetic_exposure_models"])


# --- a cut-short connectivity search never widens the corridor ---

def two_level_engine(provider):
    from pathfinding.corridor import CorridorSpec
    from pathfinding.optimizer import RoutingEngine
    return RoutingEngine(lambda o, d: provider, specs=(CorridorSpec(), CorridorSpec(0.3, 10_000.0)), anchor_deg=0.001)


def test_cancel_during_graph_load_does_not_widen():
    from test_api import FakeProvider
    cancel = threading.Event()

    class CancellingProvider(FakeProvider):
        def corridor(self, origin, destination, spec):
            cancel.set()  # e.g. the HTTP request times out while the graph loads
            return super().corridor(origin, destination, spec)

    provider = CancellingProvider()
    with pytest.raises(PlanCancelled):
        two_level_engine(provider).plan(RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART), ClearExposure(),
                                        cancel=cancel)
    assert provider.loads == 1


def test_exhausted_budget_does_not_widen(monkeypatch):
    from dataclasses import replace

    from pathfinding import optimizer
    from test_api import FakeProvider
    real = optimizer.search_route

    def truncated(*args, **kw):
        route = real(*args, **kw)
        return replace(route, path=replace(route.path, status="no_path"),
                       stats=replace(route.stats, truncated=True))
    monkeypatch.setattr(optimizer, "search_route", truncated)
    provider = FakeProvider()
    plan = two_level_engine(provider).plan(RouteRequest(FORK_ORIGIN, FORK_DESTINATION, DEPART), ClearExposure())
    assert plan.status == "timeout" and provider.loads == 1 and plan.routes == ()
