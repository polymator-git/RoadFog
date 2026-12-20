import os

import httpx
import pytest

# Most tests drive the engine with made-up fog, which a server refuses unless
# told otherwise. Tests of the real defaults remove these again.
os.environ["FOGROUTE_DEFAULT_EXPOSURE_MODEL"] = "synthetic"
os.environ["FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE"] = "1"

from services import weather_api, weather_store
from pathfinding.geo import haversine_m
from pathfinding.graph import RoadGraph
from pathfinding.schemas import Coordinate, EdgeId, RoadEdge, RoadNode


@pytest.fixture(autouse=True)
def weather_offline(tmp_path_factory, monkeypatch):
    """No test may reach the weather service, nor the real forecast store and its record of calls."""
    send = httpx.AsyncHTTPTransport.handle_async_request

    async def guarded(self, request):
        if "open-meteo" in request.url.host:
            raise AssertionError(f"a test tried to reach {request.url.host}")
        return await send(self, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded)
    monkeypatch.setenv("FOGROUTE_WEATHER_DB", str(tmp_path_factory.mktemp("weather") / "weather.sqlite"))
    monkeypatch.setattr(weather_api, "CHECK_RUNS", False)
    weather_store.reset()
    yield
    weather_store.reset()


# A small synthetic town. Spacing is roughly 1 km.
#
#   4 ---- 5 ---- 6
#   |      |      |
#   1 ==== 2 ---- 3 ---- 7 (dead end)        8 ---- 9 (island)
#
# 1->2 has two parallel roads (keys 0 and 1). 2->5 is one-way (northbound).
POSITIONS = {
    1: (28.00, 77.00), 2: (28.00, 77.01), 3: (28.00, 77.02), 4: (28.01, 77.00),
    5: (28.01, 77.01), 6: (28.01, 77.02), 7: (28.00, 77.03),
    8: (28.00, 77.06), 9: (28.00, 77.07),
}
# (u, v, way, two_way, key)
ROADS = [
    (1, 2, 12, True, 0), (1, 2, 120, True, 1), (2, 3, 23, True, 0),
    (1, 4, 14, True, 0), (4, 5, 45, True, 0), (5, 6, 56, True, 0),
    (3, 6, 36, True, 0), (2, 5, 25, False, 0), (3, 7, 37, True, 0),
    (8, 9, 89, True, 0),
]


def coordinate(node):
    return Coordinate(*POSITIONS[node])


def midpoint(u, v):
    a, b = coordinate(u), coordinate(v)
    return Coordinate((a.lat + b.lat) / 2, (a.lon + b.lon) / 2)


def make_edge(u, v, way, key=0, tags=None, via=None, road_class="residential"):
    points = [coordinate(u), *([via] if via else []), coordinate(v)]
    length = sum(haversine_m(a, b) for a, b in zip(points, points[1:]))
    return RoadEdge(EdgeId(u, v, key), length, tuple(points), road_class, (way,), tags or {})


def build_town(edge_tags=None, node_tags=None, restrictions=()):
    edge_tags, node_tags = edge_tags or {}, node_tags or {}
    nodes = [RoadNode(n, *p, node_tags.get(n, {})) for n, p in POSITIONS.items()]
    edges = []
    for u, v, way, two_way, key in ROADS:
        bend = Coordinate(28.002, 77.005) if way == 120 else None
        tags = edge_tags.get(way, {})
        edges.append(make_edge(u, v, way, key, tags, bend))
        if two_way:
            edges.append(make_edge(v, u, way, key, tags, bend))
    return RoadGraph(nodes, edges, restrictions)


@pytest.fixture
def town():
    return build_town()
