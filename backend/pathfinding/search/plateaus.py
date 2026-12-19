"""Different roads for the same trip, from two shortest-path trees.

Grow one tree of fastest drives from the origin and one to the destination.
Where both use the same road in the same direction, that road is on the best
way *through itself*: neither tree would leave it. Connected runs of such
roads are plateaus. The fastest route is one long plateau; each other one is
the core of a route that a driver would recognise as a real choice, such as
the next highway over, rather than the fastest route with a kink in it.

Every plateau gives one route: the first tree to its start, the plateau, the
second tree to the destination. Two trees therefore yield every candidate at
once, each with its drive time, and so also the least extra time at which a
different road would become available.

Trees know nothing of turn restrictions, closures in time or fog. Candidates
are proposals: the caller replays each one with ``evaluate_route``.
"""

import math
import time
from dataclasses import dataclass

import numpy as np
from scipy.sparse import coo_array
from scipy.sparse.csgraph import connected_components

from ..schemas import EdgeId, PathResult, Snap
from ..traversal import path_length_m
from .arrays import GraphArrays, snap_starts

MIN_SHARE = 0.12   # a plateau shorter than this share of the fastest drive is a kink, not a choice
MAX_PROPOSALS = 60


@dataclass(frozen=True)
class Proposal:
    path: PathResult
    seconds: float   # at the fastest each road can be driven
    plateau_s: float


class Plateaus:
    """Both trees for one pair of snapped ends. ``banned``: roads to keep out of
    the trees, for turns that a replay found to be forbidden."""

    def __init__(self, context, origins, destinations, banned=()):
        self.context, self.arrays = context, GraphArrays.of(context.graph)
        arrays = self.arrays
        weights = np.where(arrays.open_edges(context.policy), context.fastest_seconds(), np.inf)
        for eid in banned:
            weights[arrays.edge_index[eid]] = np.inf
        self.weights = weights
        self.origins, self.destinations = origins, destinations
        ahead = snap_starts(arrays, origins, lambda f: 1.0 - f, weights, arrays.head)
        behind = snap_starts(arrays, destinations, lambda f: f, weights, arrays.tail)
        self.reach, self.before = self._tree(arrays.forward, ahead)
        self.left, self.after = self._tree(arrays.reverse, behind)
        self.through = self.reach + self.left
        finite = self.through[np.isfinite(self.through)]
        self.fastest_s = float(finite.min()) if len(finite) else math.inf

    def _tree(self, adjacency, starts):
        usable = {n: c for n, c in starts.items() if math.isfinite(c)}
        if not usable:
            size = len(self.arrays.node_ids)
            return np.full(size, np.inf), np.full(size, -1)
        cost, previous = adjacency.tree(self.weights, np.array(list(usable)), np.array(list(usable.values())))
        return cost, np.where((previous < 0) | (previous >= len(cost)), -1, previous)

    def proposals(self, limit_s: float) -> list[Proposal]:
        """Routes of at most ``limit_s`` (free flow), the best choices first."""
        if not math.isfinite(self.fastest_s):
            return []
        size = len(self.reach)
        tails = np.flatnonzero((self.after >= 0) & (self.through <= limit_s))
        heads = self.after[tails]
        same = self.before[heads] == tails
        tails, heads = tails[same], heads[same]
        if not len(tails):
            return []
        _, label = connected_components(coo_array((np.ones(len(tails)), (tails, heads)), shape=(size, size)),
                                        directed=False)
        runs = label[tails]
        least, most = np.full(size, np.inf), np.full(size, -np.inf)
        np.minimum.at(least, runs, self.reach[tails])
        np.maximum.at(most, runs, self.reach[heads])
        runs, first = np.unique(runs, return_index=True)
        length = most[runs] - least[runs]
        node = tails[first]
        through = self.through[node]
        good = length >= MIN_SHARE * self.fastest_s
        # A long plateau makes up for extra time: less of the route is getting there and back.
        order = np.argsort((through - length)[good] + 0.5 * (through[good] - self.fastest_s), kind="stable")
        out = []
        for n, shared in zip(node[good][order][:MAX_PROPOSALS].tolist(), length[good][order].tolist()):
            path = self.route(n)
            if path is not None:
                out.append(Proposal(path, float(self.through[n]), shared))
        return out

    def route(self, node: int) -> PathResult | None:
        """The route both trees give through ``node``."""
        nodes = [node]
        while self.before[nodes[-1]] >= 0:
            nodes.append(int(self.before[nodes[-1]]))
        nodes.reverse()
        while self.after[nodes[-1]] >= 0:
            nodes.append(int(self.after[nodes[-1]]))
        if len(set(nodes)) < len(nodes):
            return None  # passes a junction twice
        roads = [self._road(u, v) for u, v in zip(nodes, nodes[1:])]
        if None in roads:
            return None
        origin = self._end(self.origins, nodes[0], True)
        goal = self._end(self.destinations, nodes[-1], False)
        edges = (origin.edge_id, *roads, goal.edge_id)
        graph = self.context.graph
        if len(edges) > 1 and (_turns_back(edges[0], edges[1]) or _turns_back(edges[-2], edges[-1])):
            return None
        return PathResult("ok", edges, origin, goal, path_length_m(graph, edges, origin, goal),
                          tuple(graph.metadata.get("warnings", ())))

    def _road(self, u: int, v: int) -> EdgeId | None:
        ids, index = self.arrays.node_ids, self.arrays.edge_index
        best, least = None, math.inf
        for edge in self.context.graph.out_edges(ids[u]):
            if edge.id.v == ids[v] and self.weights[index[edge.id]] < least:
                best, least = edge.id, self.weights[index[edge.id]]
        return best

    def _end(self, snaps, node: int, leaving: bool) -> Snap:
        index, weights = self.arrays.edge_index, self.weights
        end = self.arrays.head if leaving else self.arrays.tail
        near = [s for s in snaps if end[index[s.edge_id]] == node]
        return min(near, key=lambda s: (1.0 - s.fraction if leaving else s.fraction) * weights[index[s.edge_id]]
                   if (1.0 - s.fraction if leaving else s.fraction) else 0.0)


def _turns_back(a: EdgeId, b: EdgeId) -> bool:
    return a.u == b.v and a.v == b.u


def plateaus_between(context, banned=()) -> Plateaus | None:
    """Trees between the ends the searches of ``context`` use: the nearest snapped roads that connect."""
    pairs = sorted((o[0].distance_m + d[0].distance_m, i, j) for i, o in enumerate(context.origin_tiers)
                   for j, d in enumerate(context.destination_tiers))
    for _, i, j in pairs:
        if (i, j) in context.dead_pairs or context.trapped(i, j):
            continue
        found = Plateaus(context, context.origin_tiers[i], context.destination_tiers[j], banned)
        if math.isfinite(found.fastest_s):
            return found
    return None
