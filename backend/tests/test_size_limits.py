"""Limits that keep one search inside the server's memory (docs/fog-routing.md, "Trip size limit")."""

from types import SimpleNamespace

import pytest

from pathfinding import api
from pathfinding.corridor import CorridorSpec, GraphTooLargeError
from pathfinding.costs import ReferenceScales
from pathfinding.ingest import build_store
from pathfinding.optimizer import GraphCache
from pathfinding.schemas import Coordinate
from pathfinding.search.time_dependent import search_route
from pathfinding.store import RegionalGraphProvider
from test_api import FakeProvider, body, client, engine
from test_fog_scenarios import BALANCED, context_of, drifting
from test_static_search import random_graph

GUWAHATI, DELHI, CHANDIGARH = (26.1445, 91.7362), (28.6139, 77.2090), (30.7333, 76.7794)


def trip(a, b):
    return {"origin": {"lat": a[0], "lon": a[1]}, "destination": {"lat": b[0], "lon": b[1]}}


@pytest.mark.parametrize("path", ["/api/v1/optimize-route", "/api/v1/routing/prewarm"])
def test_a_trip_over_the_limit_is_refused_before_any_road_is_read(path):
    provider = FakeProvider(bounds=((5, 65), (38, 98)))
    e, _ = engine(provider)
    response = client(e).post(path, json=body(**trip(GUWAHATI, DELHI)) if "optimize" in path else trip(GUWAHATI, DELHI))
    assert response.status_code == 422
    detail = response.json()["detail"]
    # The code clients already show as "too long to plan"; the reason and numbers say why.
    assert detail["code"] == "graph_too_large" and detail["reason"] == "trip_too_long"
    assert detail["distance_km"] == 1459 and detail["limit_km"] == 1000
    assert "1,459 km" in detail["message"] and "1,000 km" in detail["message"]
    assert provider.loads == 0


def test_trips_within_the_limit_pass_the_check():
    api.check_trip_size(Coordinate(*DELHI), Coordinate(*CHANDIGARH))  # 239 km: no error


def test_the_limit_applies_to_the_fork_trip_when_set_below_it(monkeypatch):
    e, provider = engine()
    assert client(e).post("/api/v1/optimize-route", json=body()).status_code == 200
    monkeypatch.setattr(api, "MAX_TRIP_KM", 0.5)
    refused = client(e).post("/api/v1/optimize-route", json=body())
    assert refused.status_code == 422 and refused.json()["detail"]["reason"] == "trip_too_long"


def graph_of(edges):
    return SimpleNamespace(edges=range(edges), forget=lambda: None)


def test_the_graph_cache_keeps_to_an_edge_budget():
    cache = GraphCache(5, max_edges=10)
    for key, size in (("a", 4), ("b", 4), ("c", 4)):
        cache.get(key, lambda size=size: graph_of(size))
    assert list(cache._graphs) == ["b", "c"]  # 12 edges would exceed 10: the oldest goes
    cache.get("huge", lambda: graph_of(50))
    assert list(cache._graphs) == ["huge"]  # the graph just loaded stays, whatever its size


def test_a_push_ceiling_truncates_the_search_instead_of_growing():
    graph = random_graph(0, size=9)
    ctx = context_of(graph, drifting(0), slowed=True, origin=Coordinate(28.002, 77.002),
                     destination=Coordinate(28.038, 77.038))
    unit = ReferenceScales(1.0, 1.0, 1.0)
    options = dict(time_resolution_s=0, max_duration_s=4 * 3600)
    free = search_route(ctx, BALANCED, unit, **options)
    assert free.path.status == "ok" and not free.stats.truncated and free.stats.pushed > 20
    capped = search_route(ctx, BALANCED, unit, max_pushed=20, **options)
    assert capped.stats.truncated and capped.stats.pushed <= 20


def test_the_store_refuses_a_corridor_from_its_index_count(tmp_path):
    node = lambda n, lat, lon: f'<node id="{n}" lat="{lat}" lon="{lon}"/>'
    way = lambda w, refs: (f'<way id="{w}">' + "".join(f'<nd ref="{r}"/>' for r in refs)
                           + '<tag k="highway" v="primary"/></way>')
    source, out = tmp_path / "x.osm", tmp_path / "x.v2.sqlite"
    source.write_text('<?xml version="1.0"?><osm version="0.6">'
                      + node(1, 27.9, 76.9) + node(2, 27.9, 77.1) + node(3, 27.9, 77.3)
                      + node(4, 28.1, 76.9) + node(5, 28.1, 77.1) + node(6, 28.1, 77.3)
                      + way(1, [1, 2, 3]) + way(2, [4, 5, 6]) + way(3, [2, 5]) + "</osm>")
    build_store(source, out, region="x")
    a, b = Coordinate(27.95, 77.05), Coordinate(28.05, 77.2)
    count = RegionalGraphProvider(out).candidate_segments(a, b, CorridorSpec())
    assert count >= 2
    assert len(RegionalGraphProvider(out, max_segments=count).corridor(a, b, CorridorSpec()).edges) > 0
    with pytest.raises(GraphTooLargeError):
        RegionalGraphProvider(out, max_segments=count - 1).corridor(a, b, CorridorSpec())


def test_the_defaults_fit_the_2_gb_task():
    """The values chosen from the measurements; change them with the docs."""
    from pathfinding.search import time_dependent
    assert api.MAX_TRIP_KM == 1000
    assert RegionalGraphProvider.DEFAULT_MAX_SEGMENTS == 700_000
    assert time_dependent.MAX_PUSHED == 500_000
    assert api.LONG_TRIP_KM == 500


def test_a_long_trip_plans_alone_and_short_ones_share(monkeypatch):
    import threading
    import time
    monkeypatch.setattr(api, "_slots", api.PlanSlots(2))
    log, lock = [], threading.Lock()

    def work(name):
        def run(cancel):
            with lock:
                log.append(("in", name))
            time.sleep(0.15)
            with lock:
                log.append(("out", name))
        return run

    jobs = [("short1", False), ("long", True), ("short2", False), ("short3", False)]
    threads = []
    for name, long in jobs:
        threads.append(threading.Thread(target=api._in_slot, args=(work(name), threading.Event(), long)))
        threads[-1].start()
        time.sleep(0.02)
    for t in threads:
        t.join()
    inside, most_inside, long_with_others = set(), 0, False
    for event, name in log:
        if event == "in":
            inside.add(name)
            long_with_others |= "long" in inside and len(inside) > 1
            most_inside = max(most_inside, len(inside))
        else:
            inside.discard(name)
    assert not long_with_others and most_inside == 2
    assert api._slots.snapshot()["running"] == 0


def test_is_long_trip():
    assert not api.is_long_trip(Coordinate(*DELHI), Coordinate(*CHANDIGARH))  # 239 km
    assert api.is_long_trip(Coordinate(*DELHI), Coordinate(26.8467, 80.9462)) is False  # Lucknow, 417 km
    assert api.is_long_trip(Coordinate(*DELHI), Coordinate(25.3176, 82.9739))  # Varanasi, 679 km
