"""Flat copies of a road graph for whole-graph shortest-path trees.

Lower bounds need one shortest-path tree over the whole corridor per
objective, arrival band and departure. Those trees ignore the clock (their
weights are fixed beforehand), so NumPy prices every road at once and SciPy's
compiled Dijkstra grows the tree. The route search itself, which does depend
on the clock, stays in ``time_dependent``.
"""

import copy
import math
from typing import Sequence

import numpy as np
from scipy.sparse import csr_array
from scipy.sparse.csgraph import dijkstra

from ..feasibility import FeasibilityPolicy
from ..travel_time import FreeFlowTravelTime

NOWHERE = -9999  # SciPy's "no predecessor"


class _Adjacency:
    """Compressed rows ``tail -> head`` plus one extra row for the starts of a tree.

    SciPy wants at most one entry per node pair; parallel roads share an entry
    holding the cheapest of them."""

    def __init__(self, tail: np.ndarray, head: np.ndarray, nodes: int):
        self.nodes = nodes
        self.order = np.lexsort((head, tail))
        t, h = tail[self.order], head[self.order]
        first = np.ones(len(t), bool)
        first[1:] = (t[1:] != t[:-1]) | (h[1:] != h[:-1])
        self.starts = np.flatnonzero(first)
        self.heads = h[self.starts].astype(np.int32)
        counts = np.bincount(t[self.starts], minlength=nodes) if len(t) else np.zeros(nodes, int)
        self.indptr = np.concatenate(([0], np.cumsum(counts))).astype(np.int32)

    def tree(self, weights: np.ndarray, starts: np.ndarray, costs: np.ndarray, limit: float = np.inf):
        """``(cost, previous)`` per node, growing from the nodes ``starts`` at initial ``costs``. ``previous`` is ``nodes`` at a start itself. Infinite weights are closed."""
        data = np.minimum.reduceat(weights[self.order], self.starts) if len(self.starts) else np.empty(0)
        data = np.concatenate((data, costs.astype(float)))
        heads = np.concatenate((self.heads, starts.astype(np.int32)))
        indptr = np.append(self.indptr, np.int32(len(heads)))
        size = self.nodes + 1
        cost, previous = dijkstra(csr_array((data, heads, indptr), shape=(size, size)), directed=True,
                                  indices=self.nodes, return_predecessors=True, limit=limit)
        return cost[:-1], previous[:-1]


class GraphArrays:
    """Nodes and edges numbered in the graph's own order. Kept with the graph."""

    @staticmethod
    def of(graph) -> "GraphArrays":
        return graph.keep("arrays", None, lambda: GraphArrays(graph))

    def __init__(self, graph):
        self.graph = graph
        self.node_ids = list(graph.nodes)
        self.node_index = {n: i for i, n in enumerate(self.node_ids)}
        self.edges = list(graph.edges.values())
        self.edge_index = {e.id: k for k, e in enumerate(self.edges)}
        count, index = len(self.edges), self.node_index
        self.tail = np.fromiter((index[e.id.u] for e in self.edges), np.int64, count)
        self.head = np.fromiter((index[e.id.v] for e in self.edges), np.int64, count)
        self.metres = np.fromiter((e.length_m for e in self.edges), float, count)
        self.forward = _Adjacency(self.tail, self.head, len(self.node_ids))
        self.reverse = _Adjacency(self.head, self.tail, len(self.node_ids))

    def by_node(self, values: np.ndarray) -> dict:
        """``{node id: value}`` for the finite entries."""
        keep = np.flatnonzero(np.isfinite(values))
        return dict(zip((self.node_ids[i] for i in keep.tolist()), values[keep].tolist()))

    def open_edges(self, policy: FeasibilityPolicy) -> np.ndarray:
        """Which roads the vehicle may ever use: everything the policy rules
        out at all times is False. Timed closures count as open, and turns are
        not considered, so the mask never hides a feasible route."""
        always = tuple(c for c in policy.closures if c.start is None and c.end is None)
        if type(policy) is not FeasibilityPolicy:
            return self._open_edges(policy, always)
        return self.graph.keep("open", (policy.profile, always, policy.allow_destination_only,
                                        policy.reject_unverifiable), lambda: self._open_edges(policy, always))

    def _open_edges(self, policy: FeasibilityPolicy, always: tuple) -> np.ndarray:
        plain, strict = copy.copy(policy), copy.copy(policy)
        plain.closures, strict.closures = (), always
        by_kind: dict = {}  # roads sharing a tag set and class share the verdict
        allowed = []
        for e in self.edges:
            kind = (id(e.tags), e.road_class)
            ok = by_kind.get(kind)
            if ok is None:
                ok = by_kind[kind] = plain.check_edge(e).allowed
            if ok and always:
                ok = strict.check_edge(e).allowed
            allowed.append(ok)
        mask = np.array(allowed, bool)
        barred = [i for i, n in enumerate(self.node_ids)
                  if (always or self.graph.nodes[n].tags) and not strict.check_node(self.graph.nodes[n]).allowed]
        if barred:
            mask &= ~np.isin(self.tail, barred)
        return mask

    def free_seconds(self, travel) -> np.ndarray | None:
        """Free-flow seconds per road, or ``None`` if ``travel`` is some other model."""
        if type(travel) is not FreeFlowTravelTime:
            return None
        def make() -> np.ndarray:
            speeds: dict = {}
            for e in self.edges:
                kind = (str(e.tags.get("maxspeed")), e.road_class)
                if kind not in speeds:
                    speeds[kind] = travel.speed_kph(e)[0] / 3.6
            return self.metres / np.fromiter(
                (speeds[str(e.tags.get("maxspeed")), e.road_class] for e in self.edges), float, len(self.edges))

        return self.graph.keep("free_seconds", travel.settings(), make)

    def cell_groups(self, cell_deg: float) -> tuple[np.ndarray, list]:
        """``(group per edge, cells per group)``: roads touching the same set of
        forecast cells form a group and always share their forecast."""
        def make() -> tuple[np.ndarray, list]:
            from ..prediction import edge_cells
            cells = edge_cells(self.graph, cell_deg)
            numbers: dict = {}
            group = np.fromiter((numbers.setdefault(cells[e.id], len(numbers)) for e in self.edges), np.int64,
                                len(self.edges))
            return group, list(numbers)

        return self.graph.keep("cell_groups", cell_deg, make)

    def edge_between(self, u: int, v: int, weights: np.ndarray):
        """The cheapest road from node id ``u`` to ``v``, as the tree used it."""
        best = min((e for e in self.graph.out_edges(u) if e.id.v == v),
                   key=lambda e: weights[self.edge_index[e.id]], default=None)
        return None if best is None or not math.isfinite(weights[self.edge_index[best.id]]) else best.id


def snap_starts(arrays: GraphArrays, snaps: Sequence, share, weights: np.ndarray, end: np.ndarray) -> dict[int, float]:
    """Tree starts for snapped ends: node ``end`` of each snapped road, at the
    cost of the part of that road still to drive (``share(fraction)``)."""
    starts: dict[int, float] = {}
    for snap in snaps:
        k = arrays.edge_index[snap.edge_id]
        cost = share(snap.fraction) * float(weights[k]) if share(snap.fraction) else 0.0
        node = int(end[k])
        if cost < starts.get(node, math.inf):
            starts[node] = cost
    return starts
