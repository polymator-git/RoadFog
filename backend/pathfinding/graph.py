"""Directed multigraph of roads, with snapping onto edges."""

from itertools import chain
from typing import Iterable, Mapping

import networkx as nx
import numpy as np

from .geo import METRES_PER_DEGREE, validate_coordinate
from .schemas import Coordinate, EdgeId, RoadEdge, RoadNode, Snap, TurnRestriction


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
        self._segments = None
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

    def _segment_arrays(self):
        if self._segments is None:
            order = sorted(self.edges)
            lines = [self.edges[e].geometry for e in order]
            sizes = np.fromiter((len(line) for line in lines), np.int64, len(lines))
            points = np.fromiter(chain.from_iterable(chain.from_iterable(lines)), float, 2 * int(sizes.sum())
                                 ).reshape(-1, 2)
            # Consecutive points form a segment, except across two roads.
            last = np.cumsum(sizes) - 1
            keep = np.ones(len(points), bool)
            keep[last] = False
            begins = np.flatnonzero(keep)
            starts, ends = points[begins], points[begins + 1]
            delta = (ends - starts) * METRES_PER_DEGREE
            delta[:, 1] *= np.cos(np.radians((starts[:, 0] + ends[:, 0]) / 2))
            lengths = np.hypot(delta[:, 0], delta[:, 1])
            counts = sizes - 1
            run = np.concatenate(([0.0], np.cumsum(lengths)))  # metres driven before each segment
            first = np.cumsum(counts) - counts
            ids = [e for e, n in zip(order, counts.tolist()) for _ in range(n)]
            self._segments = (
                ids, starts, ends,
                run[:-1] - np.repeat(run[first], counts),
                np.repeat(run[first + counts] - run[first], counts),
            )
        return self._segments

    def nearest_edges(self, point: Coordinate, max_distance_m: float) -> list[Snap]:
        """Every edge within ``max_distance_m``, nearest first.

        Uses a local flat projection around ``point``, adequate at snapping
        range. Feasibility is the caller's concern.
        """
        validate_coordinate(point)
        ids, starts, ends, offsets, totals = self._segment_arrays()
        if not ids:
            return []

        scale = np.array(
            [METRES_PER_DEGREE, METRES_PER_DEGREE * np.cos(np.radians(point.lat))]
        )
        a = (starts - point) * scale
        ab = (ends - point) * scale - a
        squared = (ab**2).sum(axis=1)
        t = np.clip(-(a * ab).sum(axis=1) / np.where(squared == 0, 1, squared), 0, 1)
        closest = a + ab * t[:, None]
        distance = np.hypot(closest[:, 0], closest[:, 1])

        best: dict[EdgeId, Snap] = {}
        within = np.flatnonzero(distance <= max_distance_m)
        for i in within[np.argsort(distance[within], kind="stable")]:
            edge_id = ids[i]
            if edge_id in best:
                continue
            along = offsets[i] + t[i] * np.sqrt(squared[i])
            fraction = float(along / totals[i]) if totals[i] > 0 else 0.0
            projected = starts[i] + (ends[i] - starts[i]) * t[i]
            best[edge_id] = Snap(
                edge_id=edge_id,
                point=Coordinate(float(projected[0]), float(projected[1])),
                fraction=min(1.0, max(0.0, fraction)),
                distance_m=float(distance[i]),
            )
        return list(best.values())
