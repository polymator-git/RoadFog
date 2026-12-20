"""Levels, cells and blocks of the store: any mix of them is one network."""

import itertools
import math
import random

import numpy as np
import pytest

from pathfinding import ingest, store
from pathfinding.corridor import CorridorSpec, GraphTooLargeError
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.graph import ArrayGraph, RoadGraph
from pathfinding.ingest import StoreValidationError, build_store
from pathfinding.prediction import edge_cells
from pathfinding.schemas import Coordinate
from pathfinding.search.arrays import GraphArrays
from pathfinding.store import (LEVELS, RegionalGraphProvider, block_of, cell_of, connect_readonly, corridor_cells,
                               corridor_places, level_for, pack, unpack)

pytest.importorskip("osmium")
CLASSES = ["trunk", "primary", "secondary", "tertiary", "unclassified", "residential"]


def town(seed: int, size: int = 9, step: float = 0.021) -> str:
    """A street grid over many cells: long ways of every class, one-ways, barriers, turn restrictions."""
    rng = random.Random(seed)
    node = lambda i, j: 1 + i * 100 + j
    parts = ['<?xml version="1.0"?><osm version="0.6">']
    for i in range(size):
        for j in range(size):
            lat, lon = 28.0 + i * step + rng.uniform(-.004, .004), 77.0 + j * step + rng.uniform(-.004, .004)
            gate = '<tag k="barrier" v="toll_booth"/>' if rng.random() < .05 else ""
            parts.append(f'<node id="{node(i, j)}" lat="{lat:.7f}" lon="{lon:.7f}">{gate}</node>')
    way, ways = 1000, []
    for k in range(size):
        for refs in ([node(k, j) for j in range(size)], [node(i, k) for i in range(size)]):
            for piece in (refs[:5], refs[4:]):
                way += 1
                ways.append((way, piece))
                tags = {"highway": rng.choice(CLASSES)}
                if rng.random() < .2:
                    tags["oneway"] = "yes"
                parts.append(f'<way id="{way}">' + "".join(f'<nd ref="{r}"/>' for r in piece)
                             + "".join(f'<tag k="{a}" v="{b}"/>' for a, b in tags.items()) + "</way>")
    for r in range(4):
        (a, refs_a), (b, refs_b) = rng.sample(ways, 2)
        shared = set(refs_a) & set(refs_b)
        if shared:
            parts.append(f'<relation id="{r + 1}"><member type="way" ref="{a}" role="from"/>'
                         f'<member type="node" ref="{shared.pop()}" role="via"/><member type="way" ref="{b}" role="to"/>'
                         '<tag k="type" v="restriction"/><tag k="restriction" v="no_left_turn"/></relation>')
    return "".join(parts) + "</osm>"


def built(tmp_path, seed, **options):
    source, out = tmp_path / f"{seed}.osm", tmp_path / f"{seed}.v2.sqlite"
    source.write_text(town(seed))
    build_store(source, out, region="town", **options)
    return RegionalGraphProvider(out)


def distances(graph, policy=FeasibilityPolicy()) -> dict:
    """Metres between all nodes, over the roads open to the vehicle."""
    arrays = GraphArrays.of(graph)
    weights = np.where(arrays.open_edges(policy), arrays.metres, np.inf)
    out = {}
    for i, n in enumerate(arrays.node_ids):
        cost, _ = arrays.forward.tree(weights, np.array([i]), np.array([0.0]))
        out[n] = dict(zip(arrays.node_ids, cost.tolist()))
    return out


def take(provider, level_of_cell) -> ArrayGraph:
    """The graph that takes every cell from the level ``level_of_cell(cell)``."""
    parts = []
    with connect_readonly(provider.path) as conn:
        for block, data in conn.execute("SELECT id, data FROM blocks ORDER BY id"):
            roads, tagsets, tags = unpack(data)
            cells = np.unique(roads.cell)
            levels = np.array([level_of_cell(int(c)) for c in cells])
            nowhere = Coordinate(0.0, 0.0)
            parts.append(provider._take(data, block >> 48, cells, levels, np.full(len(cells), 99), nowhere, nowhere,
                                        CorridorSpec()))
    return provider._build(parts, CorridorSpec(), 0.0)


@pytest.mark.parametrize("seed", range(8))
def test_any_mix_of_levels_is_one_network(tmp_path, seed):
    provider, rng = built(tmp_path, seed), random.Random(seed)
    rank = LEVELS[1].max_rank
    roads = take(provider, lambda cell: 0)
    main = RoadGraph(roads.nodes.values(), [e for e in roads.edges.values() if
                                            ingest.road_rank(e.road_class) <= rank], (), {})
    exact = distances(main)
    for pick in (lambda: 1, lambda: rng.choice([0, 1])):
        choice: dict = {}
        mixed = take(provider, lambda cell: choice.setdefault(cell, pick()))
        assert len(mixed.edges) < len(roads.edges)
        kept = RoadGraph(mixed.nodes.values(), [e for e in mixed.edges.values()
                                                if ingest.road_rank(e.road_class) <= rank], (), {})
        short = distances(kept)
        for a, b in itertools.product(kept.nodes, repeat=2):
            if a in exact and b in exact:
                assert short[a][b] == pytest.approx(exact[a][b], rel=1e-5) or short[a][b] == exact[a][b] == math.inf


@pytest.mark.parametrize("seed", range(4))
def test_every_level_keeps_barriers_turns_and_every_metre(tmp_path, seed):
    provider = built(tmp_path, seed)
    full = take(provider, lambda cell: 0)
    for level in range(1, len(LEVELS)):
        coarse = take(provider, lambda cell, level=level: level)
        ways = {e.way_ids[0] for e in coarse.edges.values()}
        for n in {*full.tagged_nodes(), *full.restrictions_at}:
            meets = any(e.way_ids[0] in ways for e in full.edges.values() if n in (e.id.u, e.id.v))
            assert (n in coarse.nodes) == meets
        assert sum(e.length_m for e in coarse.edges.values()) == pytest.approx(
            sum(e.length_m for e in full.edges.values()
                if ingest.road_rank(e.road_class) <= LEVELS[level].max_rank), rel=1e-5)


def test_array_graph_equals_the_same_graph_made_of_objects(tmp_path):
    lazy = take(built(tmp_path, 3), lambda cell: 0)
    plain = RoadGraph(lazy.nodes.values(), lazy.edges.values(),
                      [r for at in lazy.restrictions_at.values() for r in at], lazy.metadata)
    assert lazy.edges == plain.edges and dict(lazy.nodes.items()) == plain.nodes
    assert all([e.id for e in lazy.out_edges(n)] == [e.id for e in plain.out_edges(n)] for n in plain.nodes)
    for point in (Coordinate(28.05, 77.05), Coordinate(28.021, 77.042), Coordinate(28.1, 77.11)):
        ours, theirs = lazy.nearest_edges(point, 2500), plain.nearest_edges(point, 2500)
        assert len(ours) > 2 and {s.edge_id for s in ours} == {s.edge_id for s in theirs}
        known = {s.edge_id: s for s in theirs}
        for s in ours:
            assert s.distance_m == pytest.approx(known[s.edge_id].distance_m, abs=1e-6)
            assert s.fraction == pytest.approx(known[s.edge_id].fraction, abs=1e-6)
    policy = FeasibilityPolicy()
    a, b = GraphArrays.of(lazy), GraphArrays.of(plain)
    open_a, open_b = a.open_edges(policy), b.open_edges(policy)
    cells_a, cells_b = edge_cells(lazy, 0.01), edge_cells(plain, 0.01)
    for e in plain.edges:
        assert open_a[a.edge_index[e]] == open_b[b.edge_index[e]]
        assert a.metres[a.edge_index[e]] == b.metres[b.edge_index[e]]
        assert set(cells_a.get(e)) == set(cells_b.get(e))


def test_blocks_survive_packing():
    roads = store.Roads(*(np.array(c) for c in (
        [5_000_000_000, 7], [9, 5_000_000_001], [0, -1], [-1, store.JOINED_KEYS + 8], [123, 99], [12.5, 900.25],
        [2, 7], [0, 1], [1, 0], [10, 12], [0, 3], [2, 3], [280000000, 280100000, -5, 0, 7], [770000000, 1, 2, 3, -4])))
    again, tagsets, tags = unpack(pack(roads, ["{}", '{"highway": "primary"}'], {9: {"barrier": "gate"}}))
    assert all(np.array_equal(a, b) for a, b in zip(roads, again))
    assert tagsets[1] == '{"highway": "primary"}' and tags == {9: {"barrier": "gate"}}
    with pytest.raises(Exception):
        unpack(pack(roads, [], {})[:-8])


def test_a_long_corridor_thins_out_with_distance():
    a, b = Coordinate(28.6, 77.2), Coordinate(12.97, 77.59)
    cells, ranks = corridor_cells(a, b, CorridorSpec())
    at = dict(zip(cells.tolist(), ranks.tolist()))
    assert at[int(cell_of(28.0, 77.2))] == 4      # near an end: tertiary roads
    assert at[int(cell_of(25.5, 77.2))] == 3      # further out: secondary
    assert at[int(cell_of(20.0, 77.4))] == 2      # in the middle: primary and up
    assert int(cell_of(20.0, 85.0)) not in at
    assert (np.diff(cells) > 0).all()
    assert [level_for(r) for r in (0, 2, 3, 4, 5, 7)] == [3, 3, 2, 1, 0, 0]


def test_the_forecast_guess_skips_cells_without_roads(tmp_path):
    provider = built(tmp_path, 1)
    a, b = Coordinate(28.02, 77.02), Coordinate(28.1, 77.1)
    everywhere, guess = (np.column_stack(corridor_places(a, b, CorridorSpec(), p)) for p in (None, provider))
    cells = {int(cell_of(*p)) for p in guess}
    assert len(guess) < len(everywhere) and cells <= {int(cell_of(*p)) for p in everywhere}
    graph = provider.corridor(a, b, CorridorSpec())
    middles = {int(cell_of(*e.geometry[len(e.geometry) // 2])) for e in graph.edges.values()}
    assert graph.edges and middles & cells


def test_blocks_hold_their_own_cells_and_neighbours_are_close_in_the_file():
    lat, lon = np.meshgrid(np.arange(8.0, 12.0, 0.05) + 0.01, np.arange(75.0, 79.0, 0.05) + 0.01)
    for level in range(len(LEVELS)):
        blocks = block_of(level, cell_of(lat, lon))
        assert (blocks >> 48 == level).all()
        assert abs(len(np.unique(blocks)) * LEVELS[level].span**2 / lat.size - 1) < 0.2


def test_the_segment_cap_is_checked_before_anything_is_read(tmp_path, monkeypatch):
    provider = built(tmp_path, 1)
    provider.max_segments = 3
    monkeypatch.setattr(store, "unpack", lambda data: pytest.fail("read a block"))
    with pytest.raises(GraphTooLargeError):
        provider.corridor(Coordinate(28.02, 77.02), Coordinate(28.1, 77.1), CorridorSpec())


@pytest.mark.parametrize("damage", ["lose a road", "corrupt a block", "disconnected"])
def test_a_store_that_fails_its_checks_is_not_published(tmp_path, monkeypatch, damage):
    out = tmp_path / "1.v2.sqlite"
    out.write_text("the store in use")
    options = {}
    if damage == "lose a road":
        real = ingest.pack
        monkeypatch.setattr(ingest, "pack", lambda roads, *rest: real(
            roads if len(roads.u) < 2 else store.Roads(*(
                c[:-int(roads.sizes[-1])] if n in ("lat", "lon") else c[:-1]
                for n, c in zip(roads._fields, roads))), *rest))
    elif damage == "corrupt a block":
        monkeypatch.setattr(ingest, "pack", lambda *a: b"not a block")
    else:
        options["min_connected"] = 1.1
    source = tmp_path / "1.osm"
    source.write_text(town(1))
    with pytest.raises(StoreValidationError):
        build_store(source, out, region="town", **options)
    assert out.read_text() == "the store in use"
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".building")] == []


def test_chunks_do_not_change_the_result(tmp_path, monkeypatch):
    whole = take(built(tmp_path, 5), lambda cell: 0)
    again = tmp_path / "small"
    again.mkdir()
    monkeypatch.setattr(ingest, "CHUNK", 7)
    monkeypatch.setattr(ingest, "WRITE_POINTS", 5)
    pieces = built(again, 5)
    assert take(pieces, lambda cell: 0).edges == whole.edges


def test_too_little_memory_is_said_before_the_work_starts(monkeypatch):
    with pytest.raises(MemoryError, match="GB"):
        ingest.require_memory(1 << 50, "building x")


def test_every_road_knows_its_piece_of_the_network(tmp_path):
    node = lambda n, lat, lon: f'<node id="{n}" lat="{lat}" lon="{lon}"/>'
    way = lambda w, refs, kind="primary": (f'<way id="{w}">' + "".join(f'<nd ref="{r}"/>' for r in refs)
                                           + f'<tag k="highway" v="{kind}"/></way>')
    source, out = tmp_path / "x.osm", tmp_path / "x.v2.sqlite"
    source.write_text('<?xml version="1.0"?><osm version="0.6">' + node(1, 28, 77) + node(2, 28, 77.1) + node(3, 28, 77.3)
                      + node(4, 28.1, 77) + node(5, 28.1, 77.1) + way(1, [1, 2]) + way(2, [4, 5])
                      + way(3, [2, 3], "residential") + "</osm>")
    assert build_store(source, out, region="x")["counts"]["pieces"] == 2
    graph = take(RegionalGraphProvider(out), lambda cell: 0)
    assert {e.way_ids[0]: graph.piece_of(e.id) for e in graph.edges.values()} == {1: 0, 3: 0, 2: 1}
