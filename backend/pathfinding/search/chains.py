"""Roads joined where a route has no choice, for faster shortest-path trees.

Most nodes of a corridor only pass one road on to the next: their junctions
lead to roads too small to be loaded, or only a tag changes there. Between two
real junctions such roads form a chain, and a tree over chains is several
times smaller than one over roads while its costs are the same.

Only roads in the same forecast cells are joined, so a chain has one forecast.
"""

import math
from typing import Iterable

import numpy as np

from .arrays import GraphArrays, _Adjacency

NONE = -1
LONGEST_S = 90.0  # free-flow seconds of a chain


class Chains:
    """The usable roads of a graph as chains between ``anchors``.

    ``ends``: roads the trip starts or ends on; each stays a chain of its own.
    Arrays are per chain, except where they say per road or per node."""

    def __init__(self, arrays: GraphArrays, usable: np.ndarray, group: np.ndarray, free: np.ndarray,
                 ends: Iterable[int]):
        self.arrays = arrays
        nodes, count = len(arrays.node_ids), len(arrays.edges)
        tail, head = arrays.tail, arrays.head
        ends = np.array(sorted(ends), int)
        kept = usable.copy()
        kept[ends] = True
        roads = np.flatnonzero(kept)
        t, h = tail[roads], head[roads]

        # A node joins roads when it has at most two neighbours and nothing else is special.
        pairs = np.unique(np.minimum(t, h) * nodes + np.maximum(t, h))
        neighbours = np.bincount(pairs // nodes, minlength=nodes) + np.bincount(pairs % nodes, minlength=nodes)
        joins = (neighbours == 1) | (neighbours == 2)
        directed, where, repeats = np.unique(t * nodes + h, return_inverse=True, return_counts=True)
        special = (repeats[where] > 1) | (t == h)  # parallel roads and loops
        for nodes_of in (t[special], h[special], tail[ends], head[ends]):
            joins[nodes_of] = False

        # The (at most two) roads out of each joining node.
        self.out = np.full((2, nodes), NONE)
        out = roads[joins[t]]
        out = out[np.argsort(tail[out], kind="stable")]
        second = np.zeros(len(out), bool)
        second[1:] = tail[out[1:]] == tail[out[:-1]]
        self.out[0, tail[out[~second]]] = out[~second]
        self.out[1, tail[out[second]]] = out[second]

        def follow() -> np.ndarray:
            """The road after each road, per road; not back the way it came."""
            after = np.full(count, NONE)
            into = roads[joins[h]]
            for options in self.out:
                option = options[head[into]]
                good = (option != NONE) & (head[option] != tail[into])
                after[into[good]] = option[good]
            return after

        after = follow()
        has = np.flatnonzero(after != NONE)
        joins[head[has[group[has] != group[after[has]]]]] = False  # the forecast cell changes here
        after[~joins[head]] = NONE

        def sums_before(values):
            """``(previous road, first road, sums)``: each value summed over the
            roads before each road of its chain, by doubling."""
            before = np.full(count, NONE)
            has = np.flatnonzero(after != NONE)
            before[after[has]] = has
            started = before == NONE
            jump = np.where(started, np.arange(count), before)
            sums = [np.where(started, 0.0, v[jump]) for v in values]
            for _ in range(max(1, math.ceil(math.log2(count + 1)))):
                if started[jump].all():
                    break
                sums = [s + s[jump] for s in sums]
                jump = jump[jump]
            return started, jump, sums

        # Long chains would widen the windows of time in which they can be driven.
        _, _, (so_far,) = sums_before([free])
        has = np.flatnonzero(after != NONE)
        long = np.floor(so_far[has] / LONGEST_S) != np.floor(so_far[after[has]] / LONGEST_S)
        joins[head[has[long]]] = False
        after[~joins[head]] = NONE
        metres = arrays.metres
        started, jump, sums = sums_before([free, metres, np.ones(count)])
        in_chain = np.zeros(count, bool)
        in_chain[roads] = True
        in_chain &= started[jump]  # a ring without a junction has no start, and nothing leads to it
        first = np.flatnonzero(in_chain & started)
        number = np.full(count, NONE)
        number[first] = np.arange(len(first))
        self.chain = np.where(in_chain, number[jump], NONE)     # per road
        last = np.flatnonzero(in_chain & (after == NONE))
        order = np.empty(len(first), int)
        order[self.chain[last]] = last
        self.first, self.last, self.after = first, order, after
        self.tail, self.head = tail[first], head[order]          # node numbers
        self.group = group[first]
        self.usable = usable[first]                              # false only for a trip's own end road
        before_free, before_metres, before_roads = sums
        self.free = before_free[order] + free[order]
        self.metres = before_metres[order] + metres[order]
        self.roads = before_roads[order] + 1
        # Per road: what is left of its chain from its start, and what lies behind its end.
        self.rest_free = np.where(in_chain, self.free[self.chain] - before_free, 0.0)
        self.rest_metres = np.where(in_chain, self.metres[self.chain] - before_metres, 0.0)
        self.done_free = before_free + free

        self.anchors = np.flatnonzero(~joins)
        self.anchor_of = np.full(nodes, NONE)
        self.anchor_of[self.anchors] = np.arange(len(self.anchors))
        # Chains that start or end inside another lead nowhere new: not part of a tree.
        self.through = np.flatnonzero(~joins[self.tail] & ~joins[self.head])
        u, v = self.anchor_of[self.tail[self.through]], self.anchor_of[self.head[self.through]]
        self.forward = _Adjacency(u, v, len(self.anchors))
        self.reverse = _Adjacency(v, u, len(self.anchors))
        # Joining nodes with the roads out of and into them.
        self.inside = np.flatnonzero(joins & (neighbours > 0))
        self.leaving = self.out[:, self.inside]
        self.entering = np.full((2, nodes), NONE)
        into = roads[joins[h]]
        into = into[np.argsort(head[into], kind="stable")]
        second = np.zeros(len(into), bool)
        second[1:] = head[into[1:]] == head[into[:-1]]
        self.entering[0, head[into[~second]]] = into[~second]
        self.entering[1, head[into[second]]] = into[second]
        self.entering = self.entering[:, self.inside]
        self._back = [self._lookup(roads, self.head, self.rest_free) for roads in self.leaving]
        self._on = [self._lookup(roads, self.tail, self.done_free) for roads in self.entering]

    def tree(self, weights: np.ndarray, starts: np.ndarray, costs: np.ndarray, *, reverse: bool,
             limit: float = np.inf):
        """``_Adjacency.tree`` over the chains: cost per node (``inf`` inside
        chains, see ``spread``) and previous anchor per anchor."""
        side = self.reverse if reverse else self.forward
        cost, previous = side.tree(weights[self.through], self.anchor_of[starts], costs, limit)
        out = np.full(len(self.anchor_of), np.inf)
        out[self.anchors] = cost
        return out, previous

    def _lookup(self, roads: np.ndarray, node: np.ndarray, share: np.ndarray):
        """For one road per joining node: which nodes have one, its chain, the
        chain's node to count from, and ``share`` of it."""
        place = np.flatnonzero((roads != NONE) & (self.chain[roads] != NONE))
        chain = self.chain[roads[place]]
        return place, chain, node[chain], share[roads[place]], self.rest_metres[roads[place]]

    def spread_back(self, cost: np.ndarray, per_free: np.ndarray, per_metre=0.0, *, limit: float = np.inf):
        """Fill in ``cost`` (to the destination) inside chains: the rest of the
        chain at ``per_free`` a free-flow second and ``per_metre``, then on from its end."""
        best = np.full(len(self.inside), np.inf)
        for place, chain, end, free, metres in self._back:
            there = cost[end] + per_free[chain] * free
            if per_metre:
                there += per_metre * metres
            best[place] = np.minimum(best[place], there)
        best[best > limit] = np.inf
        cost[self.inside] = best
        return cost

    def spread_on(self, cost: np.ndarray, per_free: np.ndarray, limit: float = np.inf):
        """The same for costs from the origin."""
        for _ in range(2):  # chains that start inside another wait for that one
            best = np.full(len(self.inside), np.inf)
            for place, chain, start, free, _ in self._on:
                best[place] = np.minimum(best[place], cost[start] + per_free[chain] * free)
            best[best > limit] = np.inf
            cost[self.inside] = best
        return cost

    def between(self, u: int, v: int, weights: np.ndarray) -> list[int] | None:
        """Roads of the cheapest chain from anchor ``u`` to ``v``, as a tree used it."""
        side = self.forward
        row = side.heads[side.indptr[u]:side.indptr[u + 1]]
        at = np.flatnonzero(row == v)
        if not len(at):
            return None
        entry = side.indptr[u] + at[0]
        stop = side.starts[entry + 1] if entry + 1 < len(side.starts) else len(side.order)
        chains = self.through[side.order[side.starts[entry]:stop]]
        chain = chains[np.argmin(weights[chains])]
        if not math.isfinite(weights[chain]):
            return None
        road, out = int(self.first[chain]), []
        while road != NONE:
            out.append(road)
            road = int(self.after[road])
        return out
