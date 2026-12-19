"""A* lower bounds that know the loaded forecast.

The plain bounds assume free flow and no fog. With a real forecast there is
usually a little haze everywhere, so they sit far below the true cost and a
search explores the whole corridor. This bound prices every road at the best
forecast it can meet, and keeps "best" honest by asking *when* a route could
be on it.

Routes are split by arrival time into bands ``(A[i-1], A[i]]``. A route in
band ``i`` from node ``v``, left at time ``t``, costs at least::

    w_time * max(A[i-1] - t, L(v))  +  E[i](v)

- the first term: it drives until after ``A[i-1]``, and for at least the
  free-flow time ``L(v)`` to the destination;
- ``E[i](v)``: the least exposure (plus distance and penalties) to the
  destination when every road ``(x, y)`` is entered after the earliest arrival
  at ``x`` and left before the latest moment from which ``A[i]`` can still be met.

The bound is the minimum over the bands still within reach at ``t``. Earliest
arrivals and latest departures come from Dijkstra searches with constraints
relaxed, each road at the best speed forecast in any cell it touches around
that time; that is valid because speeds are FIFO. Every quantity errs towards
cheaper, so the bound is admissible and results do not depend on it.
"""

import heapq
import math
from typing import Mapping, Sequence

from ..prediction import edge_cells
from ..schemas import Snap

SAFETY = 1 - 1e-9   # on summed costs
CLOCK_S = 1e-3      # on times: far above rounding, far below relevance
# Band ends after the earliest arrival, in forecast slots. Narrow bands give
# narrow windows; on a 250 km trip eight of them cut the search tenfold over three.
BANDS = (1 / 6, 1 / 3, 1 / 2, 3 / 4, 1, 5 / 4, 3 / 2, 2)


def applies(context) -> bool:
    """The exposure's forecast is in memory, and any change in speeds comes from it."""
    return bool(getattr(context.exposure, "loaded", False)) and (
        context.travel_time_invariant or getattr(context.travel_time, "field", None) is context.exposure)


class ForecastBound:
    """``at[node]``: its bands as ``(latest t, A[i-1], E[i])``; see ``remaining``."""

    def __init__(self, context, origins: Sequence[Snap], destinations: Sequence[Snap],
                 w_time: float, w_dist: float, w_exp: float, factors: Mapping, horizon_s: float,
                 known_cost: float = math.inf):
        """``known_cost``: the cost of some feasible route; bands that cannot beat it stay coarse."""
        self.context, self.graph = context, context.graph
        self.origins, self.destinations = origins, destinations
        self.w_time, self.w_dist, self.w_exp, self.factors = w_time, w_dist, w_exp, factors
        self.horizon = horizon_s
        self.field = context.exposure
        self.cells, self.slot_s = edge_cells(self.graph, self.field.cell_deg), self.field.slot_s
        self.departs = context.start.timestamp()
        travel = context.travel_time
        self.factor_of = None if context.travel_time_invariant else travel.fastest_factor
        self.slowest = 1.0 if self.factor_of is None else travel.slowest_factor
        # Windows and conditions do not depend on the objective: every search
        # of this departure between the same snaps shares them.
        key = (tuple((s.edge_id, s.fraction) for s in origins),
               tuple((s.edge_id, s.fraction) for s in destinations), horizon_s)
        self.best, self.windows = context.forecast_windows.setdefault(key, ({}, {}))
        self.reverse = context._reverse_adjacency()
        self.seconds_left = context.lower_bounds(destinations)[0]
        if "earliest" not in self.windows:
            self.windows["earliest"] = self._earliest()
        self.earliest = self.windows["earliest"]
        self.at: dict[int, tuple] = {}
        self._build(known_cost)

    def remaining(self, node: int, t: float) -> float | None:
        """Lower bound on the cost still to come at ``node``, reached ``t`` s after
        departure; ``None`` when the horizon can no longer be met."""
        bands = self.at.get(node)
        if bands is None:
            return None
        left, w_time, best = self.seconds_left[node], self.w_time, math.inf
        for latest, begins, rest in bands:
            if t <= latest:
                drive = begins - t
                cost = w_time * (drive if drive > left else left) + rest
                if cost < best:
                    best = cost
        return None if best == math.inf else best * SAFETY

    def route_bound(self) -> float:
        """A cost no route from any of the origins can beat."""
        out = math.inf
        for snap in self.origins:
            edge = self.graph.edges[snap.edge_id]
            rest = self.remaining(edge.id.v, 0.0)  # driving the origin road only adds cost
            if rest is not None:
                out = min(out, rest)
        return out

    # --- forecast ---

    def _conditions(self, eid, first_s: float, last_s: float) -> tuple[float, float]:
        """(least exposure per second, best speed factor) on a road in an interval."""
        key = (self.cells[eid], int((self.departs + first_s) // self.slot_s),
               int((self.departs + last_s) // self.slot_s))
        found = self.best.get(key)
        if found is None:
            rate, visibility = self.field.best_conditions(*key)
            found = self.best[key] = (rate, 1.0 if self.factor_of is None else self.factor_of(visibility))
        return found

    # --- searches ---

    def _earliest(self) -> dict:
        heap = []
        fastest = self.context._fastest_seconds

        def leave(eid, t, seconds):
            return t + seconds / self._conditions(eid, t, t + seconds / self.slowest)[1]

        for snap in self.origins:
            edge = self.graph.edges[snap.edge_id]
            heap.append((leave(edge.id, 0.0, (1.0 - snap.fraction) * fastest(edge)), edge.id.v))
        heapq.heapify(heap)
        reached: dict[int, float] = {}
        while heap:
            t, node = heapq.heappop(heap)
            if node in reached:
                continue
            left = self.seconds_left.get(node)
            if left is None or t - CLOCK_S + left > self.horizon:
                continue
            reached[node] = t
            for edge in self.graph.out_edges(node):
                if edge.id.v not in reached:
                    heapq.heappush(heap, (leave(edge.id, t, fastest(edge)), edge.id.v))
        return {n: t - CLOCK_S for n, t in reached.items()}

    def _latest(self, arrival: float) -> dict:
        """Node -> latest departure from it that can still arrive by ``arrival``."""
        if arrival in self.windows:
            return self.windows[arrival]
        earliest, heap = self.earliest, []

        def enter(eid, t, seconds):
            return t - seconds / self._conditions(eid, t - seconds / self.slowest, t)[1]

        for snap in self.destinations:
            edge = self.graph.edges[snap.edge_id]
            t = enter(edge.id, arrival, snap.fraction * self.context._fastest_seconds(edge))
            if edge.id.u in earliest and earliest[edge.id.u] <= t + CLOCK_S:
                heap.append((-t, edge.id.u))
        heapq.heapify(heap)
        latest: dict[int, float] = {}
        while heap:
            t, node = heapq.heappop(heap)
            if node in latest:
                continue
            latest[node] = -t
            for u, seconds, _, eid in self.reverse.get(node, ()):
                reach = earliest.get(u)
                if reach is None or u in latest:
                    continue
                entered = enter(eid, -t, seconds)
                if reach <= entered + CLOCK_S:
                    heapq.heappush(heap, (-entered, u))
        self.windows[arrival] = {n: t + CLOCK_S for n, t in latest.items()}
        return self.windows[arrival]

    def _least_cost(self, latest: dict, arrival: float) -> dict:
        """``E``: least cost to the destination besides the time itself, arriving by ``arrival``."""
        earliest, factors = self.earliest, self.factors
        w_time, w_dist, w_exp = self.w_time, self.w_dist, self.w_exp

        def price(eid, seconds, metres, first, last):
            rate, speed = self._conditions(eid, first, last)
            seconds /= speed
            cost = w_exp * rate * seconds + w_dist * metres
            factor = factors.get(eid)
            # A penalty multiplies the whole cost; the plain time is counted apart.
            return cost if factor is None else factor * cost + (factor - 1.0) * w_time * seconds

        heap = []
        for snap in self.destinations:
            edge = self.graph.edges[snap.edge_id]
            if edge.id.u in latest:
                heap.append((snap.fraction * price(edge.id, self.context._fastest_seconds(edge), edge.length_m,
                                                   earliest[edge.id.u], arrival), edge.id.u))
        heapq.heapify(heap)
        cost: dict[int, float] = {}
        while heap:
            c, node = heapq.heappop(heap)
            if node in cost:
                continue
            cost[node] = c
            last = latest[node]
            for u, seconds, metres, eid in self.reverse.get(node, ()):
                if u in cost or u not in latest:
                    continue
                first = earliest[u]
                if first <= last:
                    heapq.heappush(heap, (c + price(eid, seconds, metres, first, last), u))
        return cost

    def _build(self, known_cost: float) -> None:
        arrival = math.inf
        for snap in self.destinations:
            edge = self.graph.edges[snap.edge_id]
            t = self.earliest.get(edge.id.u)
            if t is not None:
                seconds = snap.fraction * self.context._fastest_seconds(edge)
                arrival = min(arrival, t + seconds / self._conditions(edge.id, t, t + seconds / self.slowest)[1])
        arrival -= CLOCK_S
        if arrival > self.horizon:
            return
        ends = [e for e in (arrival + b * self.slot_s for b in BANDS) if e < self.horizon] + [self.horizon]
        starts = [arrival, *ends[:-1]]

        # Widest windows first: valid for every band, and enough to rule some out.
        widest = self._latest(self.horizon)
        any_band = self._least_cost(widest, self.horizon)
        roots = {self.graph.edges[s.edge_id].id.v for s in self.origins}
        least = min((any_band[n] for n in roots if n in any_band), default=math.inf)
        refined = 0
        while refined < len(ends) - 1 and self.w_time * starts[refined] + least < known_cost:
            refined += 1
        at = {n: [(widest[n], starts[refined], c)] for n, c in any_band.items()}
        for begins, ends_at in zip(starts[:refined], ends):
            latest = self._latest(ends_at)
            for n, c in self._least_cost(latest, ends_at).items():
                at[n].append((latest[n], begins, c))
        self.at = {n: tuple(bands) for n, bands in at.items()}
