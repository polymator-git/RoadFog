"""A* lower bounds that know the loaded forecast, and the routes behind them.

The plain bounds assume free flow and no fog. With a real forecast there is
usually a little haze everywhere, so they sit far below the true cost and a
search explores the whole corridor. This bound prices every road at the best
forecast it can meet, and keeps "best" honest by asking *when* a route could
be on it.

Routes are split by arrival time into bands ``(A[i-1], A[i]]``. A route in
band ``i`` from node ``v``, left at time ``t``, costs at least::

    w_time * max(A[i-1] - t, L(v))  +  E[i](v)

- the first term: it drives until after ``A[i-1]``, and for at least the
  fastest time ``L(v)`` to the destination;
- ``E[i](v)``: the least exposure (plus distance and penalties) to the
  destination when every road ``(x, y)`` is entered after the earliest arrival
  at ``x`` and left before the latest moment from which ``A[i]`` can still be met.

The bound is the minimum over the bands still within reach at ``t``.

Everything comes from shortest-path trees with fixed weights (``arrays``). A
road's weight uses the best forecast in any cell it touches during a window of
time that no useful route can leave. Windows start from free-flow times and
tighten in rounds: better windows give slower best speeds, which give better
windows. Every quantity errs towards cheaper, so the bound is admissible and
results do not depend on it.

A tree's own route from the origin is usually the best route or close to it.
``routes`` hands these to the search, which prices them exactly: a cost to
beat, and the answer when the bound proves nothing beats it by more than the
tolerance.
"""

import math
from typing import Mapping, Sequence

import numpy as np

from ..schemas import EdgeId, Snap
from .arrays import GraphArrays, snap_starts

SAFETY = 1 - 1e-9   # on summed costs
CLOCK_S = 1e-3      # on times: far above rounding, far below relevance
TICK_S = 1e-6       # clocks are datetimes: every road's time is rounded to a microsecond
ROUNDS = 2          # of window tightening
# Band ends after the earliest arrival, in forecast slots. Narrow bands give
# narrow windows; on a 250 km trip eight of them cut the search tenfold over three.
BANDS = (1 / 6, 1 / 3, 1 / 2, 3 / 4, 1, 5 / 4, 3 / 2, 2)


def applies(context) -> bool:
    """The exposure's forecast is in memory, and any change in speeds comes from it."""
    return bool(getattr(context.exposure, "loaded", False)) and (
        context.travel_time_invariant or getattr(context.travel_time, "field", None) is context.exposure)


def _split(starts: Mapping[int, float]) -> tuple[np.ndarray, np.ndarray]:
    return np.array(list(starts), int), np.array(list(starts.values()), float)


class Conditions:
    """Least exposure per second and best speed factor per road and time window.

    Holds range minima over the forecast's time slots (a sparse table), so any
    window of any length is two lookups. Outside the loaded slots nothing is
    known: no exposure, full speed."""

    def __init__(self, context, arrays: GraphArrays):
        field, travel = context.exposure, context.travel_time
        self.slot_s = field.slot_s
        self.group, groups = arrays.cell_groups(field.cell_deg)
        cells = sorted({c for group in groups for c in group})
        self.first_slot, rates, visibility = field.lattice(cells)
        # One unknown slot at either end; every time outside the forecast lands there.
        rates = np.pad(rates, ((0, 0), (1, 1)))
        if context.travel_time_invariant:
            factors = np.ones_like(rates)
        else:
            values, where = np.unique(visibility, return_inverse=True)  # unknown visibility is nan
            factor = np.array([travel.fastest_factor(None if math.isnan(v) else v) for v in values.tolist()])
            factors = np.pad(factor[where].reshape(visibility.shape), ((0, 0), (1, 1)), constant_values=1.0)
        number = {cell: i for i, cell in enumerate(cells)}
        members = [[number[c] for c in cells] for cells in groups]
        self.rate = self._table(np.array([rates[m].min(axis=0) for m in members]))
        self.slowness = self._table(np.array([1.0 / factors[m].max(axis=0) for m in members]))  # 1 / best factor
        self.slots = rates.shape[1]

    @staticmethod
    def _table(values: np.ndarray) -> np.ndarray:
        """``[k][group, s]``: minimum over the ``2**k`` slots from ``s``."""
        out, width = [values], 1
        while 2 * width <= values.shape[1]:
            last, shifted = out[-1], out[-1].copy()
            shifted[:, :-width] = np.minimum(last[:, :-width], last[:, width:])
            out.append(shifted)
            width *= 2
        return np.stack(out)

    def slot(self, clock: np.ndarray) -> np.ndarray:
        """Column of each moment (seconds since the epoch)."""
        at = np.floor(np.clip(clock / self.slot_s, -1e15, 1e15)).astype(np.int64) - self.first_slot + 1
        return np.clip(at, 0, self.slots - 1)

    def best(self, table: np.ndarray, group, first: np.ndarray, last: np.ndarray) -> np.ndarray:
        """Minimum over slots ``first..last`` (columns) for each group."""
        last = np.maximum(first, last)
        power = np.frexp((last - first + 1).astype(float))[1] - 1  # largest power of two within the window
        return np.minimum(table[power, group, first], table[power, group, last - (1 << power) + 1])


class ForecastBound:
    """Bands as ``(latest t per node, A[i-1], E[i] per node)``; see ``remaining``."""

    def __init__(self, context, origins: Sequence[Snap], destinations: Sequence[Snap],
                 w_time: float, w_dist: float, w_exp: float, factors: Mapping, horizon_s: float,
                 known_cost: float = math.inf, price=None):
        """``known_cost``: the cost of some feasible route; bands that cannot
        beat it stay coarse. ``price(route)``: the exact cost of a route of this
        bound (``inf`` if it is not feasible); routes found on the way then
        lower ``known_cost`` too."""
        self.arrays = arrays = GraphArrays.of(context.graph)
        self.origins, self.destinations = origins, destinations
        self.w_time, self.w_dist, self.w_exp = w_time, w_dist, w_exp
        self.horizon = horizon_s
        self.price_route = price
        self.known_cost = known_cost
        self.penalty = None
        if factors:
            self.penalty = np.ones(len(arrays.edges))
            for eid, factor in factors.items():
                self.penalty[arrays.edge_index[eid]] = factor
        # Windows and conditions do not depend on the objective: every search
        # of this departure between the same snaps shares them.
        key = (tuple((s.edge_id, s.fraction) for s in origins),
               tuple((s.edge_id, s.fraction) for s in destinations), horizon_s)
        self.windows = context.forecast_windows.get(key)
        if self.windows is None:
            self.windows = context.forecast_windows[key] = Windows(context, origins, destinations, horizon_s)
        self.index = arrays.node_index
        self.bands: list[tuple] = []
        self.left = self.windows.left_list
        self.routes: dict = {}  # edges -> route of one of the trees
        self._build()

    def remaining(self, node: int, t: float) -> float | None:
        """Lower bound on the cost still to come at ``node``, reached ``t`` s after
        departure; ``None`` when the horizon can no longer be met."""
        i = self.index[node]
        left, w_time, best = self.left[i], self.w_time, math.inf
        for latest, begins, rest in self.bands:
            if t <= latest[i]:
                drive = begins - t
                cost = w_time * (drive if drive > left else left) + rest[i]
                if cost < best:
                    best = cost
        return None if best == math.inf else best * SAFETY

    def route_bound(self) -> float:
        """A cost no route from any of the origins can beat."""
        rests = (self.remaining(self.arrays.graph.edges[s.edge_id].id.v, 0.0) for s in self.origins)
        return min((r for r in rests if r is not None), default=math.inf)  # the origin road only adds cost

    # --- construction ---

    def _tree(self, rate: np.ndarray, seconds: np.ndarray, closed: np.ndarray):
        """Least cost to the destination besides the time itself, and its tree."""
        arrays = self.arrays
        weights = self.w_exp * rate * seconds + self.w_dist * arrays.metres
        if self.penalty is not None:
            # A penalty multiplies the whole cost; the plain time is counted apart.
            weights = self.penalty * weights + (self.penalty - 1.0) * self.w_time * seconds
        weights = np.where(closed, np.inf, weights)
        starts = snap_starts(arrays, self.destinations, lambda f: f, weights, arrays.tail)
        starts = {n: c for n, c in starts.items() if math.isfinite(c)}
        cost, towards = arrays.reverse.tree(weights, *_split(starts))
        return cost, towards, weights

    def _offer(self, rate, seconds, closed) -> None:
        """Price the best route of a tree that also counts the time."""
        if self.price_route is None:
            return
        arrays = self.arrays
        weights = self.w_exp * rate * seconds + self.w_dist * arrays.metres + self.w_time * seconds
        if self.penalty is not None:
            weights = self.penalty * weights
        weights = np.where(closed, np.inf, weights)
        starts = snap_starts(arrays, self.destinations, lambda f: f, weights, arrays.tail)
        starts = {n: c for n, c in starts.items() if math.isfinite(c)}
        if not starts:
            return
        cost, towards = arrays.reverse.tree(weights, *_split(starts))
        self._follow(cost, towards, weights)

    def _follow(self, cost, towards, weights) -> None:
        arrays = self.arrays
        best, origin = math.inf, None
        for snap in self.origins:
            k = arrays.edge_index[snap.edge_id]
            # The origin road may be closed to later entry but is being driven already.
            first = (1.0 - snap.fraction) * (float(weights[k]) if math.isfinite(weights[k]) else 0.0)
            total = first + float(cost[arrays.head[k]])
            if total < best:
                best, origin = total, snap
        if origin is None:
            return
        end = len(arrays.node_ids)
        edges: list[EdgeId] = [origin.edge_id]
        at = int(arrays.head[arrays.edge_index[origin.edge_id]])
        while towards[at] != end:
            after = int(towards[at])
            edge = arrays.edge_between(arrays.node_ids[at], arrays.node_ids[after], weights) if after >= 0 else None
            if edge is None:
                return
            edges.append(edge)
            at = after
        goals = [s for s in self.destinations if arrays.graph.edges[s.edge_id].id.u == arrays.node_ids[at]]
        goal = min(goals, key=lambda s: s.fraction * weights[arrays.edge_index[s.edge_id]] if s.fraction else 0.0)
        edges.append(goal.edge_id)
        route = (tuple(edges), origin, goal)
        if route[0] not in self.routes:
            self.routes[route[0]] = route
            self.known_cost = min(self.known_cost, self.price_route(route))

    def _build(self) -> None:
        w = self.windows
        if w.arrival > self.horizon:
            return
        slot_s = w.conditions.slot_s
        ends = [e for e in (w.arrival + b * slot_s for b in BANDS) if e < self.horizon] + [self.horizon]
        starts = [w.arrival, *ends[:-1]]

        # First a good route: every road at the forecast met when driving fast.
        self._offer(*w.at_earliest())
        # Widest windows next: valid for every band, and enough to rule some out.
        rate, seconds, closed, widest = w.band(self.horizon)
        any_band, towards, weights = self._tree(rate, seconds, closed)
        if self.price_route is not None:
            self._follow(any_band, towards, weights)
        arrays = self.arrays
        roots = [int(arrays.head[arrays.edge_index[s.edge_id]]) for s in self.origins]
        least = min((float(any_band[r]) for r in roots), default=math.inf)
        refined = 0
        while refined < len(ends) - 1 and self.w_time * starts[refined] + least < self.known_cost:
            refined += 1
        self.bands = [(widest, starts[refined], memoryview(any_band))]
        for begins, ends_at in zip(starts[:refined], ends):
            rate, seconds, closed, latest = w.band(ends_at)
            cost, towards, weights = self._tree(rate, seconds, closed)
            self.bands.append((latest, begins, memoryview(cost)))


class Windows:
    """When each road can be driven by a route of one departure that arrives in time."""

    def __init__(self, context, origins, destinations, horizon_s: float):
        self.arrays = arrays = GraphArrays.of(context.graph)
        self.origins, self.destinations, self.horizon = origins, destinations, horizon_s
        self.departs = context.start.timestamp()
        self.free = context.fastest_seconds()
        self.open = arrays.open_edges(context.policy)
        shared = context.shared
        if "conditions" not in shared:
            shared["conditions"] = Conditions(context, arrays)
        self.conditions = shared["conditions"]

        tail, head = arrays.tail, arrays.head
        # ``reach``: earliest arrival per node. ``left``: least seconds to the destination.
        seconds = np.where(self.open, self.free, np.inf)
        reach, left = self._reach(seconds), self._left(seconds)
        for _ in range(ROUNDS):
            enter, leave = reach[tail], horizon_s - left[head]
            closed = ~self.open | ~(enter <= leave + 2 * CLOCK_S)
            slowness = self._best(self.conditions.slowness, enter, leave, closed)
            seconds = np.where(closed, np.inf, self.free * slowness)
            reach, left = self._reach(seconds), self._left(seconds)
        self.reach, self.left = reach, left
        self.left_list = memoryview(left)
        arrival = math.inf
        for snap in destinations:
            k = arrays.edge_index[snap.edge_id]
            arrival = min(arrival, float(reach[tail[k]])
                          + (snap.fraction * float(seconds[k]) if math.isfinite(seconds[k])
                             else snap.fraction * float(self.free[k])))
        self.arrival = arrival - CLOCK_S
        self._bands: dict = {}
        self._early = None

    def _snapped(self, snaps, share, seconds, end):
        # The snapped roads themselves may lie outside the windows of through
        # traffic; their free-flow time is always a valid bound.
        usable = np.where(np.isfinite(seconds), seconds, self.free)
        return _split(snap_starts(self.arrays, snaps, share, usable, end))

    def _reach(self, seconds):
        cost, _ = self.arrays.forward.tree(seconds, *self._snapped(self.origins, lambda f: 1.0 - f, seconds,
                                                                  self.arrays.head), limit=self.horizon + 1)
        return cost - CLOCK_S

    def _left(self, seconds):
        cost, _ = self.arrays.reverse.tree(seconds, *self._snapped(self.destinations, lambda f: f, seconds,
                                                                  self.arrays.tail), limit=self.horizon + 1)
        return cost * SAFETY - CLOCK_S

    def _best(self, table, enter, leave, closed):
        c = self.conditions
        enter, leave = np.where(closed, 0.0, enter), np.where(closed, 0.0, leave)
        return c.best(table, c.group, c.slot(self.departs + enter), c.slot(self.departs + leave))

    def _price(self, enter, leave, closed):
        """``(least exposure per second, least seconds)`` per road; the minimum of
        each over the window, so their product bounds the exposure."""
        rate = self._best(self.conditions.rate, enter, leave, closed)
        return rate, np.maximum(self.free * self._best(self.conditions.slowness, enter, leave, closed) - TICK_S, 0.0)

    def band(self, arrival: float):
        """``(rate, seconds, closed, latest)`` for routes arriving by ``arrival``."""
        known = self._bands.get(arrival)
        if known is None:
            tail, head = self.arrays.tail, self.arrays.head
            enter = self.reach[tail]
            # Destination roads are left at the destination, part of the way along.
            leave = arrival - self.left[head]
            ends = [self.arrays.edge_index[s.edge_id] for s in self.destinations]
            leave[ends] = arrival
            closed = ~self.open | ~(enter <= leave + 2 * CLOCK_S)
            rate, seconds = self._price(enter, leave, closed)
            left = self._left(np.where(closed, np.inf, seconds))
            leave = arrival - left[head]
            leave[ends] = arrival
            closed |= ~(enter <= leave + 2 * CLOCK_S)
            rate, seconds = self._price(enter, leave, closed)
            latest = np.where(np.isfinite(left), arrival - left + CLOCK_S, -np.inf)
            known = self._bands[arrival] = (rate, seconds, closed, memoryview(latest))
        return known

    def at_earliest(self):
        """Every road at the forecast met when reached as early as possible."""
        if self._early is None:
            enter = self.reach[self.arrays.tail]
            closed = ~self.open | ~np.isfinite(enter)
            rate, seconds = self._price(enter, enter, closed)
            self._early = (rate, seconds, closed)
        return self._early
