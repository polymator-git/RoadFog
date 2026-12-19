"""Directed multigraph of roads, with snapping onto edges.

Two kinds share one interface. ``RoadGraph`` is made of road objects: small
graphs, other sources and tests. ``ArrayGraph`` is made of arrays, as a store
delivers them, and creates a road object only when somebody asks for that
road: a corridor holds hundreds of thousands, of which a search meets a few
thousand. Code that needs *every* road works on the arrays both provide
(``ends``, ``metres``, ``kinds``, ``lines``), in the order of ``edges``.
"""

from itertools import chain
from typing import Callable, Iterable, Mapping, NamedTuple

import networkx as nx
import numpy as np

from .geo import METRES_PER_DEGREE, validate_coordinate
from .schemas import Coordinate, EdgeId, RoadEdge, RoadNode, Snap, TurnRestriction


class Lines(NamedTuple):
    """The geometry of a graph cut into straight pieces. The two directions of a
    road may share a line, driven ``backward`` by one of them."""

    starts: np.ndarray    # (piece, 2): lat, lon
    ends: np.ndarray
    offsets: np.ndarray   # per piece: metres of its line before it
    first: np.ndarray     # per line: its first piece; one more entry closes the last
    totals: np.ndarray    # per line: metres
    line: np.ndarray      # per edge
    backward: np.ndarray  # per edge


def cut_lines(points: np.ndarray, sizes: np.ndarray, line: np.ndarray, backward: np.ndarray) -> Lines:
    """``points`` of consecutive lines with ``sizes`` points each."""
    last = np.cumsum(sizes) - 1
    keep = np.ones(len(points), bool)
    keep[last] = False  # consecutive points form a piece, except across two lines
    begins = np.flatnonzero(keep)
    starts, ends = points[begins], points[begins + 1]
    delta = (ends - starts) * METRES_PER_DEGREE
    delta[:, 1] *= np.cos(np.radians((starts[:, 0] + ends[:, 0]) / 2))
    counts = sizes - 1
    run = np.concatenate(([0.0], np.cumsum(np.hypot(delta[:, 0], delta[:, 1]))))
    first = np.concatenate(([0], np.cumsum(counts)))
    return Lines(starts, ends, run[:-1] - np.repeat(run[first[:-1]], counts), first,
                 run[first[1:]] - run[first[:-1]], line, backward)


class RoadGraph:
    """Immutable-by-convention road network (``metadata`` aside)."""

    def __init__(
        self,
        nodes: Iterable[RoadNode],
        edges: Iterable[RoadEdge],
        restrictions: Iterable[TurnRestriction] = (),
        metadata: Mapping | None = None,
    ):
        self.nodes = {node.id: node for node in nodes}
        self.edges: dict[EdgeId, RoadEdge] = {}
        for edge in edges:
            if edge.id in self.edges:
                raise ValueError(f"duplicate edge id {edge.id}")
            if edge.id.u not in self.nodes or edge.id.v not in self.nodes:
                raise ValueError(f"edge {edge.id} references an unknown node")
            self.edges[edge.id] = edge

        self._out: dict[int, list[RoadEdge]] = {n: [] for n in self.nodes}
        for edge_id in sorted(self.edges):  # deterministic expansion order
            self._out[edge_id.u].append(self.edges[edge_id])

        self.restrictions_at: dict[int, list[TurnRestriction]] = {}
        for restriction in restrictions:
            self.restrictions_at.setdefault(restriction.via_node, []).append(restriction)

        self.metadata = dict(metadata or {})
        self._lines = None
        self._kept: dict = {}  # see ``keep``
        self._nx = None

    @property
    def nx_graph(self) -> nx.MultiDiGraph:
        """NetworkX view (built on first use) for reference algorithms."""
        if self._nx is None:
            self._nx = nx.MultiDiGraph()
            self._nx.add_nodes_from(self.nodes)
            for edge_id, edge in self.edges.items():
                self._nx.add_edge(*edge_id, length_m=edge.length_m)
        return self._nx

    def out_edges(self, node_id: int) -> list[RoadEdge]:
        return self._out[node_id]

    def keep(self, kind: str, key, make, limit: int = 4):
        """``make()`` once per ``key`` and kept with the graph: for facts that
        follow from the roads and a few settings, so that requests served by
        the same graph share them. At most ``limit`` keys per kind, oldest out."""
        known = self._kept.setdefault(kind, {})
        value = known.get(key)
        if value is None:
            value = make()
            while len(known) >= limit:
                known.pop(next(iter(known)), None)
            known[key] = value
        return value

    def forget(self) -> None:
        """Drop what ``keep`` holds (it refers back to the graph), so that memory
        is freed with the last user. Requests still using the graph rebuild it."""
        self._kept = {}

    # --- every road at once, numbered in the order of ``edges`` ---

    def edge_numbers(self) -> dict:
        """``{edge id: number}``"""
        return self.keep("numbers", None, lambda: {e: k for k, e in enumerate(self.edges)})

    def edge_at(self, number: int) -> RoadEdge:
        return self.keep("rows", None, lambda: list(self.edges.values()))[number]

    def ends(self) -> tuple[np.ndarray, np.ndarray]:
        """Per edge, the numbers of its nodes in the order of ``nodes``."""
        index = {n: i for i, n in enumerate(self.nodes)}
        return (np.fromiter((index[e.u] for e in self.edges), np.int64, len(self.edges)),
                np.fromiter((index[e.v] for e in self.edges), np.int64, len(self.edges)))

    def metres(self) -> np.ndarray:
        return np.fromiter((e.length_m for e in self.edges.values()), float, len(self.edges))

    def kinds(self) -> tuple[np.ndarray, list[RoadEdge]]:
        """Roads with the same tags and class form a kind: ``(kind per edge, one road of each)``."""
        numbers, examples, kind = {}, [], []
        for e in self.edges.values():
            k = numbers.setdefault((id(e.tags), e.road_class), len(examples))
            if k == len(examples):
                examples.append(e)
            kind.append(k)
        return np.array(kind, np.int64), examples

    def edges_on(self, ways: frozenset) -> Iterable[EdgeId]:
        """Edges that belong to one of these OSM ways."""
        return [e.id for e in self.edges.values() if ways.intersection(e.way_ids)] if ways else []

    def piece_of(self, edge_id: EdgeId) -> int | None:
        """The connected part of the source's whole network that holds the edge, if the source says.
        No road at all, loaded or not, joins two different ones."""
        return None

    def tagged_nodes(self) -> Iterable[int]:
        return [n.id for n in self.nodes.values() if n.tags]

    def lines(self) -> Lines:
        if self._lines is None:
            shapes = [e.geometry for e in self.edges.values()]
            sizes = np.fromiter((len(s) for s in shapes), np.int64, len(shapes))
            points = np.fromiter(chain.from_iterable(chain.from_iterable(shapes)), float, 2 * int(sizes.sum())
                                 ).reshape(-1, 2)
            self._lines = cut_lines(points, sizes, np.arange(len(shapes)), np.zeros(len(shapes), bool))
        return self._lines

    def nearest_edges(self, point: Coordinate, max_distance_m: float) -> list[Snap]:
        """Every edge within ``max_distance_m``, nearest first.

        Uses a local flat projection around ``point``, adequate at snapping
        range. Feasibility is the caller's concern.
        """
        validate_coordinate(point)
        lines = self.lines()
        if not len(lines.starts):
            return []

        scale = np.array([METRES_PER_DEGREE, METRES_PER_DEGREE * np.cos(np.radians(point.lat))])
        a = (lines.starts - point) * scale
        ab = (lines.ends - point) * scale - a
        squared = (ab**2).sum(axis=1)
        t = np.clip(-(a * ab).sum(axis=1) / np.where(squared == 0, 1, squared), 0, 1)
        closest = a + ab * t[:, None]
        distance = np.hypot(closest[:, 0], closest[:, 1])

        best: dict[int, tuple] = {}  # line -> (distance, share driven, point)
        within = np.flatnonzero(distance <= max_distance_m)
        for i in within[np.argsort(distance[within], kind="stable")].tolist():
            line = int(np.searchsorted(lines.first, i, side="right")) - 1
            if line in best:
                continue
            total, offset = lines.totals[line], lines.offsets[i]
            stop = total if i + 1 == lines.first[line + 1] else lines.offsets[i + 1]
            along = offset + t[i] * (stop - offset)
            fraction = min(1.0, max(0.0, float(along / total))) if total > 0 else 0.0
            projected = lines.starts[i] + (lines.ends[i] - lines.starts[i]) * t[i]
            best[line] = (float(distance[i]), fraction, Coordinate(float(projected[0]), float(projected[1])))
        snaps = []
        for k in np.flatnonzero(np.isin(lines.line, np.fromiter(best, np.int64, len(best)))).tolist():
            metres, fraction, where = best[int(lines.line[k])]
            snaps.append(Snap(self.edge_at(k).id, where, 1.0 - fraction if lines.backward[k] else fraction, metres))
        return sorted(snaps, key=lambda s: (s.distance_m, s.edge_id))


class _OnDemand(dict):
    """A read-only dict of ``index`` whose values are made when first looked up."""

    def __init__(self, index: dict, make: Callable):
        super().__init__()
        self.index, self._make = index, make

    def __missing__(self, key):
        value = self[key] = self._make(self.index[key])
        return value

    def get(self, key, default=None):
        return self[key] if key in self.index else default

    def __contains__(self, key):
        return key in self.index

    def __len__(self):
        return len(self.index)

    def __iter__(self):
        return iter(self.index)

    def __bool__(self):
        return bool(self.index)

    def keys(self):
        return self.index.keys()

    def values(self):
        return (self[k] for k in self.index)

    def items(self):
        return ((k, self[k]) for k in self.index)

    def __eq__(self, other):
        return len(self) == len(other) and all(k in other and v == other[k] for k, v in self.items())

    __hash__ = None


class RoadTable(NamedTuple):
    """Roads as columns, one row per road whichever way it may be driven."""

    u: np.ndarray             # node ids
    v: np.ndarray
    key_forward: np.ndarray   # -1: not allowed that way
    key_backward: np.ndarray
    length_m: np.ndarray
    way: np.ndarray
    road_class: np.ndarray    # number in ``classes``
    tagset: np.ndarray        # number in ``tagsets``
    sizes: np.ndarray         # points per road
    points: np.ndarray        # (point, 2) lat, lon of all roads in turn
    classes: list[str]
    tagsets: list[Mapping]
    piece: np.ndarray | None = None  # connected part of the source's whole network


class _Rows:
    """Makes the road objects of an ``ArrayGraph``. Apart from it, so that the graph
    is in no reference cycle and its memory is freed with the last user."""

    def __init__(self, table: RoadTable, ids, row, backward, node_ids, node_at, node_tags):
        self.table, self.ids, self.row, self.backward = table, ids, row, backward
        self.node_ids, self.node_at, self.node_tags = node_ids, node_at, node_tags
        self.starts = np.concatenate(([0], np.cumsum(table.sizes)))

    def node(self, i: int) -> RoadNode:
        node = int(self.node_ids[i])
        return RoadNode(node, *self.node_at[i].tolist(), self.node_tags.get(node, {}))

    def edge(self, k: int) -> RoadEdge:
        t, row = self.table, int(self.row[k])
        points = [Coordinate(*p) for p in t.points[self.starts[row]:self.starts[row + 1]].tolist()]
        return RoadEdge(self.ids[k], float(t.length_m[row]), tuple(points[::-1] if self.backward[k] else points),
                        t.classes[t.road_class[row]], (int(t.way[row]),), t.tagsets[t.tagset[row]])


class ArrayGraph(RoadGraph):
    """A road network from a ``RoadTable``; see the module notes."""

    def __init__(self, table: RoadTable, node_tags: Mapping[int, Mapping], restrictions=(), metadata=None):
        self.table = table
        there, back = np.flatnonzero(table.key_forward >= 0), np.flatnonzero(table.key_backward >= 0)
        row = np.concatenate((there, back))
        backward = np.concatenate((np.zeros(len(there), bool), np.ones(len(back), bool)))
        ids, where = np.unique(np.concatenate((table.u, table.v)), return_inverse=True)
        u, v = where[:len(table.u)], where[len(table.u):]
        tail, head = np.where(backward, v[row], u[row]), np.where(backward, u[row], v[row])
        key = np.where(backward, table.key_backward[row], table.key_forward[row])
        order = np.lexsort((key, head, tail))  # deterministic, and the roads out of a node are neighbours
        self._row, self._backward = row[order], backward[order]
        self._tail, self._head = tail[order], head[order]
        self._first_out = np.concatenate(([0], np.cumsum(np.bincount(tail, minlength=len(ids))))).tolist()
        self._ids = list(map(EdgeId._make, zip(ids[self._tail].tolist(), ids[self._head].tolist(),
                                               key[order].tolist())))
        self._numbers = dict(zip(self._ids, range(len(self._ids))))
        if len(self._numbers) != len(self._ids):
            raise ValueError("duplicate edge ids")
        self._node_row = dict(zip(ids.tolist(), range(len(ids))))
        last = np.cumsum(table.sizes) - 1
        at = np.empty((len(ids), 2))
        at[u], at[v] = table.points[last - table.sizes + 1], table.points[last]
        self._node_tags = {n: t for n, t in node_tags.items() if n in self._node_row}
        rows = _Rows(table, self._ids, self._row, self._backward, ids, at, self._node_tags)
        self.nodes = _OnDemand(self._node_row, rows.node)
        self.edges = _OnDemand(self._numbers, rows.edge)
        self._out: dict[int, list[RoadEdge]] = {}
        self.restrictions_at = {}
        for restriction in restrictions:
            self.restrictions_at.setdefault(restriction.via_node, []).append(restriction)
        self.metadata = dict(metadata or {})
        self._lines, self._kept, self._nx = None, {}, None

    def out_edges(self, node_id: int) -> list[RoadEdge]:
        out = self._out.get(node_id)
        if out is None:
            i = self._node_row[node_id]
            edges = self.edges
            out = self._out[node_id] = [edges[e] for e in self._ids[self._first_out[i]:self._first_out[i + 1]]]
        return out

    def edge_numbers(self) -> dict:
        return self._numbers

    def edge_at(self, number: int) -> RoadEdge:
        return self.edges[self._ids[number]]

    def ends(self) -> tuple[np.ndarray, np.ndarray]:
        return self._tail, self._head

    def metres(self) -> np.ndarray:
        return self.table.length_m[self._row]

    def kinds(self) -> tuple[np.ndarray, list[RoadEdge]]:
        t = self.table
        _, example, kind = np.unique((t.tagset.astype(np.int64) * len(t.classes) + t.road_class)[self._row],
                                     return_index=True, return_inverse=True)
        return kind, [self.edge_at(k) for k in example.tolist()]

    def edges_on(self, ways: frozenset) -> Iterable[EdgeId]:
        if not ways:
            return []
        there = np.isin(self.table.way[self._row], np.fromiter(ways, np.int64, len(ways)))
        return [self._ids[k] for k in np.flatnonzero(there).tolist()]

    def piece_of(self, edge_id: EdgeId) -> int | None:
        piece = self.table.piece
        return None if piece is None else int(piece[self._row[self._numbers[edge_id]]])

    def tagged_nodes(self) -> Iterable[int]:
        return list(self._node_tags)

    def lines(self) -> Lines:
        if self._lines is None:
            self._lines = cut_lines(self.table.points, self.table.sizes, self._row, self._backward)
        return self._lines
