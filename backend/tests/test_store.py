"""Regional ingestion from an OSM file, store queries and region selection."""

import json

import pytest

from pathfinding.corridor import CorridorSpec, CoverageError, GraphTooLargeError, route_with_expansion
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.geo import in_rings, parse_poly
from pathfinding.ingest import build_store, main
from pathfinding.regions import RegionConfig, RegionRegistry, store_path
from pathfinding.schemas import Coordinate, EdgeId
from pathfinding.store import RegionalGraphProvider
from pathfinding.traversal import validate_path

pytest.importorskip("osmium")

NODES = {
    1: (28.00, 77.00), 2: (28.00, 77.05), 3: (28.00, 77.10), 4: (28.00, 77.15),
    5: (28.00, 77.20), 6: (28.01, 77.00), 7: (28.01, 77.02), 8: (28.03, 77.10),
    9: (28.01, 77.15), 10: (28.01, 77.16), 11: (27.99, 77.00), 12: (27.99, 77.20),
    13: (28.002, 77.075), 14: (28.005, 77.005), 15: (28.01, 77.14),
    16: (28.30, 77.10), 17: (28.30, 77.11),
}
NODE_TAGS = {6: {"barrier": "gate"}}
# way id: (refs, tags)
WAYS = {
    100: ([1, 2, 3, 4, 5], {"highway": "primary", "maxspeed": "60", "name": "Main"}),
    101: ([2, 13, 3], {"highway": "primary"}),                 # parallel to 100
    200: ([1, 6, 7], {"highway": "residential"}),              # near origin, gated
    300: ([3, 8], {"highway": "residential"}),                 # off-corridor detail
    400: ([4, 9], {"highway": "tertiary", "oneway": "yes"}),
    401: ([9, 10], {"highway": "tertiary", "oneway": "-1"}),
    500: ([11, 12], {"highway": "motorway"}),                   # implied one-way
    600: ([1, 14], {"highway": "footway"}),                    # not drivable
    700: ([4, 15], {"highway": "tertiary", "oneway": "reversible"}),
    800: ([5, 999], {"highway": "primary"}),                   # node 999 missing
    900: ([16, 17], {"highway": "secondary"}),                 # far away
    1000: ([5, 13], {"highway": "service", "service": "parking_aisle"}),
}
RELATIONS = [
    (1, [("way", 100, "from"), ("node", 3, "via"), ("way", 300, "to")], "no_left_turn"),
    (2, [("way", 100, "from"), ("way", 101, "via"), ("way", 100, "to")], "no_u_turn"),
]
ORIGIN, DESTINATION = Coordinate(28.0002, 77.001), Coordinate(28.0002, 77.199)


def osm_xml() -> str:
    def tags(d):
        return "".join(f'<tag k="{k}" v="{v}"/>' for k, v in d.items())

    parts = ['<?xml version="1.0"?><osm version="0.6">']
    for n, (lat, lon) in NODES.items():
        parts.append(f'<node id="{n}" lat="{lat}" lon="{lon}">{tags(NODE_TAGS.get(n, {}))}</node>')
    for w, (refs, t) in WAYS.items():
        parts.append(f'<way id="{w}">' + "".join(f'<nd ref="{r}"/>' for r in refs) + tags(t) + "</way>")
    for r, members, value in RELATIONS:
        body = "".join(f'<member type="{t}" ref="{ref}" role="{role}"/>' for t, ref, role in members)
        parts.append(f'<relation id="{r}">{body}{tags({"type": "restriction", "restriction": value})}</relation>')
    return "".join(parts) + "</osm>"


@pytest.fixture
def store(tmp_path):
    source = tmp_path / "sample.osm"
    source.write_text(osm_xml())
    out = store_path("sample", tmp_path)
    meta = build_store(source, out, region="sample")
    return out, meta


def corridor(path, spec=CorridorSpec(), **kwargs):
    return RegionalGraphProvider(path, **kwargs).corridor(ORIGIN, DESTINATION, spec)


def ways_in(graph):
    return {e.way_ids[0] for e in graph.edges.values()}


def test_build_counts_and_drops(store):
    _, meta = store
    assert meta["dropped_ways"] == {
        "not drivable": 2, "time-varying oneway": 1, "missing nodes": 1,
    }
    assert meta["unsupported_restrictions"] == 1
    assert meta["counts"]["restrictions"] == 1
    assert meta["counts"]["barrier_nodes"] == 1


def test_ways_split_at_shared_nodes_and_keys_separate_parallels(store):
    graph = corridor(store[0])
    main_road = sorted(e for e in graph.edges if graph.edges[e].way_ids == (100,))
    assert len(main_road) == 8  # 4 pieces, both directions
    assert {EdgeId(2, 3, 0), EdgeId(2, 3, 1), EdgeId(3, 2, 0), EdgeId(3, 2, 1)} <= set(graph.edges)
    assert graph.edges[EdgeId(2, 3, 0)].way_ids == (100,)
    assert graph.edges[EdgeId(2, 3, 1)].way_ids == (101,)
    assert len(graph.edges[EdgeId(2, 3, 1)].geometry) == 3
    assert graph.edges[EdgeId(1, 2, 0)].tags["maxspeed"] == "60"


def test_directions(store):
    graph = corridor(store[0])
    assert EdgeId(11, 12, 0) in graph.edges and EdgeId(12, 11, 0) not in graph.edges
    assert EdgeId(4, 9, 0) in graph.edges and EdgeId(9, 4, 0) not in graph.edges
    assert EdgeId(10, 9, 0) in graph.edges and EdgeId(9, 10, 0) not in graph.edges


def test_corridor_keeps_major_roads_and_endpoint_detail_only(store):
    graph = corridor(store[0])
    assert ways_in(graph) == {100, 101, 200, 400, 401, 500}
    assert graph.nodes[6].tags["barrier"] == "gate"
    assert graph.restrictions_at[3][0].to_way == 300
    wider = corridor(store[0], CorridorSpec(max_rank=6, min_buffer_m=5000))
    assert 300 in ways_in(wider) and 900 not in ways_in(wider)
    assert graph.metadata["region"] == "sample"
    assert graph.metadata["corridor"]["buffer_m"] == 5000


def test_edge_identity_is_stable_across_builds_and_corridors(store, tmp_path):
    again = tmp_path / "again.sqlite"
    build_store(tmp_path / "sample.osm", again, region="sample")
    first, second = corridor(store[0]), corridor(again)
    assert first.edges == second.edges
    wide = corridor(store[0], CorridorSpec(max_rank=7))
    assert all(wide.edges[e] == first.edges[e] for e in first.edges)


def test_route_through_store(store):
    policy = FeasibilityPolicy()
    graph, result = route_with_expansion(
        RegionalGraphProvider(store[0]), ORIGIN, DESTINATION, policy
    )
    assert result.status == "ok"
    assert {graph.edges[e].way_ids[0] for e in result.edges} <= {100, 101}
    assert validate_path(graph, policy, result.edges) == []


def test_segment_cap(store):
    with pytest.raises(GraphTooLargeError):
        corridor(store[0], max_segments=3)


def test_coverage(store, tmp_path):
    provider = RegionalGraphProvider(store[0])
    assert provider.covers(ORIGIN)
    with pytest.raises(CoverageError):
        provider.corridor(ORIGIN, Coordinate(10.0, 77.0), CorridorSpec())


def test_registry_selects_smallest_covering_region(store, tmp_path):
    big = tmp_path / "big.osm"
    xml = osm_xml().replace('<node id="17" lat="28.3"', '<node id="17" lat="29.5"')
    big.write_text(xml)
    build_store(big, store_path("big", tmp_path), region="big")
    configs = {r: RegionConfig(r, r, "file://") for r in ("sample", "big", "unbuilt")}
    registry = RegionRegistry(configs, tmp_path)
    assert registry.available() == ["big", "sample"]
    assert registry.select(ORIGIN, DESTINATION).region == "sample"
    assert registry.select(ORIGIN, Coordinate(29.0, 77.1)).region == "big"
    with pytest.raises(CoverageError) as error:
        registry.select(ORIGIN, Coordinate(35.0, 77.0))
    assert str(tmp_path) not in str(error.value)  # reaches API clients: no server paths


def test_poly_parsing_with_hole():
    text = "zone\n1\n 0 0\n 10 0\n 10 10\n 0 10\nEND\n!hole\n 4 4\n 6 4\n 6 6\n 4 6\nEND\nEND\n"
    rings = parse_poly(text)
    assert len(rings) == 2
    assert in_rings(Coordinate(2, 2), rings)
    assert not in_rings(Coordinate(5, 5), rings)
    assert not in_rings(Coordinate(20, 20), rings)


def test_cli_builds_from_local_file(tmp_path, capsys):
    source = tmp_path / "sample.osm"
    source.write_text(osm_xml())
    config = tmp_path / "regions.toml"
    config.write_text('[regions.sample]\nname = "Sample"\nsource_url = "https://example.invalid/x.pbf"\n')
    assert main(["sample", "--pbf", str(source), "--config", str(config), "--data-dir", str(tmp_path)]) == 0
    assert store_path("sample", tmp_path).exists()
    assert json.loads(capsys.readouterr().out)["counts"]["segments"] > 0
