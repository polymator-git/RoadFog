import httpx
import networkx as nx
import pytest

from pathfinding.corridor import CorridorSpec, GraphTooLargeError, route_with_expansion
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.geo import BoundingBox, bounds_for
from pathfinding.osm import parse_restrictions
from pathfinding.overpass import OverpassGraphProvider, cache_key
from pathfinding.schemas import Coordinate, EdgeId

pytest.importorskip("osmnx")

ORIGIN, DESTINATION = Coordinate(28.000, 77.000), Coordinate(28.000, 77.020)


def raw_graph():
    graph = nx.MultiDiGraph(crs="epsg:4326")
    graph.add_node(1, x=77.000, y=28.000)
    graph.add_node(2, x=77.010, y=28.000, barrier="toll_booth")
    graph.add_node(3, x=77.020, y=28.000)
    for u, v, way in ((1, 2, 100), (2, 3, 200)):
        graph.add_edge(u, v, 0, osmid=way, length=980.0, highway="primary", maxheight="4")
    return graph


def relation(via_type="node", value="no_straight_on"):
    return {
        "tags": {"type": "restriction", "restriction": value},
        "members": [
            {"role": "from", "type": "way", "ref": 100},
            {"role": "via", "type": via_type, "ref": 2},
            {"role": "to", "type": "way", "ref": 200},
        ],
    }


def provider(tmp_path, calls, restrictions=lambda box: []):
    def fetch(box):
        calls.append(box)
        return raw_graph()

    return OverpassGraphProvider(tmp_path, fetch_graph=fetch, fetch_restrictions=restrictions)


def test_cache_identity():
    box = bounds_for((ORIGIN, DESTINATION), 1000)
    assert cache_key(box) == cache_key(bounds_for((ORIGIN, DESTINATION), 1000))
    assert cache_key(box) != cache_key(bounds_for((ORIGIN, DESTINATION), 1001))


def test_cache_round_trip_preserves_attributes(tmp_path):
    calls = []
    source = provider(tmp_path, calls)
    box = bounds_for((ORIGIN, DESTINATION), 1000)
    first, second = source.load(box), source.load(box)
    assert len(calls) == 1
    assert first.edges == second.edges
    edge = second.edges[EdgeId(1, 2, 0)]
    assert edge.way_ids == (100,) and edge.tags["maxheight"] == "4"
    assert second.nodes[2].tags["barrier"] == "toll_booth"


def test_restriction_failure_is_flagged_then_retried(tmp_path):
    attempts = []

    def flaky(box):
        attempts.append(box)
        if len(attempts) == 1:
            raise httpx.ConnectError("down")
        return [relation()]

    calls = []
    source = provider(tmp_path, calls, flaky)
    box = bounds_for((ORIGIN, DESTINATION), 1000)
    degraded = source.load(box)
    assert not degraded.metadata["restrictions_available"]
    assert any("unavailable" in w for w in degraded.metadata["warnings"])
    recovered = source.load(box)
    assert recovered.restrictions_at[2][0].to_way == 200
    assert len(calls) == 1


def test_unsupported_restrictions_are_counted():
    parsed, unsupported = parse_restrictions([relation(), relation(via_type="way")])
    assert len(parsed) == 1 and unsupported == 1


def test_area_cap(tmp_path):
    with pytest.raises(GraphTooLargeError):
        provider(tmp_path, []).load(BoundingBox(28, 76, 31, 78))


SPECS = [CorridorSpec(0, 1000, 4, 1000), CorridorSpec(0, 2000, 4, 2000), CorridorSpec(0, 4000, 4, 4000)]


def test_corridor_expands_then_stops_when_no_route(tmp_path):
    calls = []
    source = provider(tmp_path, calls)
    _, result = route_with_expansion(source, DESTINATION, ORIGIN, FeasibilityPolicy(), specs=SPECS)
    assert result.status == "no_route"  # the fixture is one-way eastbound
    areas = [box.area_km2 for box in calls]
    assert len(areas) == 3 and areas == sorted(areas)


@pytest.mark.live
def test_live_small_delhi_region(tmp_path):
    origin, destination = Coordinate(28.7041, 77.1025), Coordinate(28.7150, 77.1150)
    graph, result = route_with_expansion(
        OverpassGraphProvider(tmp_path), origin, destination, FeasibilityPolicy(),
        specs=SPECS[:1],
    )
    assert result.status == "ok", result
    print(len(graph.nodes), len(graph.edges), len(result.edges), result.length_m,
          graph.metadata)
