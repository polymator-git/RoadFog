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

Everything comes from shortest-path trees with fixed weights over chains of
roads (``chains``; "road" below means such a chain). A road's weight uses the best forecast in any cell it touches during a window of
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

from ..schemas import Snap
from .arrays import GraphArrays, snap_starts
from .chains import Chains
from .hops import chains_of

SAFETY = 1 - 1e-9   # on summed costs
CLOCK_S = 1e-3      # on times: far above rounding, far below relevance
TICK_S = 1e-6       # clocks are datetimes: every road's time is rounded to a microsecond
ROUNDS = 2          # of window tightening
# Band ends after the earliest arrival, in forecast slots. Narrow bands give
# narrow windows. Late arrivals need them as much as early ones: they are what a
# bound is too generous about when fog clears.
BANDS = tuple(k / 3 for k in range(1, 8))


def applies(context) -> bool:
    """The exposure's forecast is in memory, and any change in speeds comes from it."""
    return bool(getattr(context.exposure, "loaded", False)) and (
        context.travel_time_invariant or getattr(context.travel_time, "field", None) is context.exposure)


def least_known_drive(context) -> float:
    """Fastest seconds from origin to destination on roads the loaded forecast covers at
    some time; ``inf`` if there is no such way. Then no route can have a known exposure,
    and one tree says so, where a search for one would try every pair of snapped roads."""
    if not applies(context):
        return 0.0
    field, arrays = context.exposure, GraphArrays.of(context.graph)
    group, sets = arrays.cell_groups(field.cell_deg)
    known = {cell: field.knows(cell) for cells in sets for cell in cells}
    covered = np.array([all(known[c] for c in cells) for cells in sets], bool)[group]
    weights = np.where(covered & arrays.open_edges(context.policy), context.fastest_seconds(), np.inf)
    origins = [s for tier in context.origin_tiers for s in tier]
    destinations = [s for tier in context.destination_tiers for s in tier]
    if {s.edge_id for s in origins} & {s.edge_id for s in destinations}:
        return 0.0  # perhaps along one road
    starts = {n: c for n, c in snap_starts(arrays, origins, lambda f: 1.0 - f, weights, arrays.head).items()
              if math.isfinite(c) and c >= 0}
    if not starts:
        return math.inf
    cost, _ = arrays.forward.tree(weights, np.array(list(starts)), np.array(list(starts.values())))
    return min((float(cost[arrays.tail[k]]) + (s.fraction * float(weights[k]) if s.fraction else 0.0)
                for s in destinations for k in (arrays.edge_index[s.edge_id],)), default=math.inf)


def _starts(chains: Chains, snaps: Sequence[Snap], share, weights: np.ndarray, end: np.ndarray):
    """Tree starts ``(nodes, costs)`` for snapped ends: node ``end`` of each snapped
    road, at the cost of the part of that road still to drive (``share(fraction)``)."""
    starts: dict[int, float] = {}
    for snap in snaps:
        k = chains.chain[chains.arrays.edge_index[snap.edge_id]]
        cost = share(snap.fraction) * float(weights[k]) if share(snap.fraction) else 0.0
        node = int(end[k])
        if cost < starts.get(node, math.inf) and math.isfinite(cost):
            starts[node] = cost
    return np.array(list(starts), int), np.array(list(starts.values()), float)


def _pair(origins, destinations) -> tuple:
    return (tuple((s.edge_id, s.fraction) for s in origins), tuple((s.edge_id, s.fraction) for s in destinations))


def out_of_reach(context, origins, destinations, horizon_s: float) -> bool:
    """Known from an earlier bound, at any departure: even at free flow no route
    joins these roads within ``horizon_s``."""
    return horizon_s <= context.shared.get(("too far", *_pair(origins, destinations)), -math.inf)


class Conditions:
    """Least exposure per second and best speed limit per road and time window.

    Holds range minima over the forecast's time slots (a sparse table), so any
    window of any length is two lookups. Outside the loaded slots nothing is
    known: no exposure, full speed.

    Speeds are kept as the speed model's ``inverse`` of its limit (``speed.py``),
    least over a group's cells: the best limit any of them allows. ``slowness``
    turns it into the least slowness of a chain of roads: for a speed cap,
    ``max(1, average free-flow speed / cap)``, since a chain of roads of
    lengths ``l_i`` and free-flow speeds ``v_i`` takes ``sum l_i / min(v_i, c)
    >= max(sum l_i / v_i, sum l_i / c)``."""

    def __init__(self, context, arrays: GraphArrays):
        field, travel = context.exposure, context.travel_time
        self.slot_s = field.slot_s
        _, groups = arrays.cell_groups(field.cell_deg)
        cells = sorted({c for group in groups for c in group})
        self.first_slot, rates, visibility = field.lattice(cells)
        # One unknown slot at either end; every time outside the forecast lands there.
        rates = np.pad(rates, ((0, 0), (1, 1)))
        self.model = None if context.travel_time_invariant else travel.speed_model
        if self.model is None:
            inverses = np.ones_like(rates)  # free flow: factor 1
        else:
            values, where = np.unique(visibility, return_inverse=True)  # unknown visibility is nan
            inverse = np.array([self.model.inverse(travel.limit_of(None if math.isnan(v) else v))
                                for v in values.tolist()])
            neutral = self.model.inverse(self.model.NEUTRAL)
            inverses = np.pad(inverse[where].reshape(visibility.shape), ((0, 0), (1, 1)), constant_values=neutral)
        number = {cell: i for i, cell in enumerate(cells)}
        members = [[number[c] for c in cells] for cells in groups]
        self.rate = self._table(np.array([rates[m].min(axis=0) for m in members]))
        self.inverse = self._table(np.array([inverses[m].min(axis=0) for m in members]))
        self.slots = rates.shape[1]

    def slowness(self, inverse: np.ndarray, speed: np.ndarray) -> np.ndarray:
        """Least slowness of chains of average free-flow ``speed`` (m/s) under the
        best limit ``inverse``."""
        return inverse if self.model is None else self.model.slowness(speed, inverse)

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
        # Windows and conditions do not depend on the objective: every search
        # of this departure between the same snaps shares them.
        key = (*_pair(origins, destinations), horizon_s)
        self.windows = context.forecast_windows.get(key)
        if self.windows is None:
            self.windows = context.forecast_windows[key] = Windows(context, origins, destinations, horizon_s)
        self.chains = chains = self.windows.chains
        # The share by which penalties raise the cost of each road's seconds and metres.
        self.extra_s = self.extra_m = None
        if factors:
            self.extra_s, self.extra_m = np.zeros(len(chains.free)), np.zeros(len(chains.free))
            free = context.fastest_seconds()
            for eid, factor in factors.items():
                road = arrays.edge_index[eid]
                chain = chains.chain[road]
                if chain >= 0:
                    self.extra_s[chain] += (factor - 1.0) * float(free[road]) / max(float(chains.free[chain]), 1e-12)
                    self.extra_m[chain] += (factor - 1.0) * float(arrays.metres[road])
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

    def _weights(self, rate, seconds, closed, time: bool):
        """Cost of each road, with or without its plain time. Penalties multiply
        the whole cost; what they add to the time is never left out."""
        weights = self.w_exp * rate * seconds + self.w_dist * self.chains.metres
        if time:
            weights += self.w_time * seconds
        if self.extra_s is not None:
            weights += self.extra_s * (self.w_exp * rate + self.w_time) * seconds + self.w_dist * self.extra_m
        return np.where(closed, np.inf, weights)

    def _tree(self, rate: np.ndarray, seconds: np.ndarray, closed: np.ndarray):
        """Least cost to the destination besides the time itself, and its tree."""
        chains = self.chains
        weights = self._weights(rate, seconds, closed, time=False)
        cost, towards = chains.tree(weights, *_starts(chains, self.destinations, lambda f: f, weights, chains.tail),
                                    reverse=True)
        # Inside a chain only its plain share counts: which part a penalty is on is not kept.
        per_free = np.where(closed, np.inf, self.w_exp * rate * seconds / np.maximum(chains.free, 1e-12))
        return chains.spread_back(cost, per_free, self.w_dist), towards, weights

    def _offer(self, rate, seconds, closed) -> None:
        """Price the best route of a tree that also counts the time."""
        if self.price_route is None:
            return
        chains = self.chains
        weights = self._weights(rate, seconds, closed, time=True)
        starts = _starts(chains, self.destinations, lambda f: f, weights, chains.tail)
        if len(starts[0]):
            cost, towards = chains.tree(weights, *starts, reverse=True)
            self._follow(cost, towards, weights)

    def _follow(self, cost, towards, weights) -> None:
        arrays, chains = self.arrays, self.chains
        best, origin = math.inf, None
        for snap in self.origins:
            k = chains.chain[arrays.edge_index[snap.edge_id]]
            # The origin road may be closed to later entry but is being driven already.
            first = (1.0 - snap.fraction) * (float(weights[k]) if math.isfinite(weights[k]) else 0.0)
            total = first + float(cost[chains.head[k]])
            if total < best:
                best, origin = total, snap
        if origin is None:
            return
        end = len(chains.anchors)
        roads: list[int] = []
        at = int(chains.anchor_of[arrays.head[arrays.edge_index[origin.edge_id]]])
        while towards[at] != end:
            after = int(towards[at])
            chain = chains.between(at, after, weights) if after >= 0 else None
            if chain is None:
                return
            roads += chain
            at = after
        node = arrays.node_ids[chains.anchors[at]]
        goals = [s for s in self.destinations if s.edge_id.u == node]
        goal = min(goals, key=lambda s: s.fraction * weights[chains.chain[arrays.edge_index[s.edge_id]]]
                   if s.fraction else 0.0)
        edges = (origin.edge_id, *(arrays.edge_at(k).id for k in roads), goal.edge_id)
        if edges not in self.routes:
            route = self.routes[edges] = (edges, origin, goal)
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
        shared = context.shared
        self.chains = chains = chains_of(context, origins, destinations)
        self.free, self.open = chains.free, chains.usable
        if "conditions" not in shared:
            shared["conditions"] = Conditions(context, arrays)
        self.conditions = shared["conditions"]
        # Average free-flow speed of each chain, for speed caps.
        self.speed = chains.metres / np.maximum(chains.free, 1e-12)
        self.by_distance = (not context.travel_time_invariant
                            and getattr(context.travel_time, "risk_basis", "time") == "distance")

        tail, head = chains.tail, chains.head
        # ``reach``: earliest arrival per node. ``left``: least seconds to the destination.
        seconds = np.where(self.open, self.free, np.inf)
        slowness = np.where(self.open, 1.0, np.inf)
        reach, left = self._reach(seconds, slowness), self._left(seconds, slowness)
        goals = [tail[chains.chain[arrays.edge_index[s.edge_id]]] for s in destinations]
        if not np.isfinite(reach[goals]).any() and not {s.edge_id for s in origins} & {s.edge_id for s in destinations}:
            # (Along one road no junction needs to be reached.)
            far = ("too far", *_pair(origins, destinations))
            shared[far] = max(horizon_s, shared.get(far, -math.inf))
        for _ in range(ROUNDS):
            enter, leave = reach[tail], horizon_s - left[head]
            closed = ~self.open | ~(enter <= leave + 2 * CLOCK_S)
            slowness = self._slowness(enter, leave, closed)
            slowness = np.where(closed, np.inf, slowness)
            seconds = np.where(closed, np.inf, self.free * slowness)
            reach, left = self._reach(seconds, slowness), self._left(seconds, slowness)
        self.reach, self.left = reach, left
        self.left_list = memoryview(left)
        arrival = math.inf
        for snap in destinations:
            k = chains.chain[arrays.edge_index[snap.edge_id]]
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
        return _starts(self.chains, snaps, share, usable, end)

    def _reach(self, seconds, slowness):
        limit, chains = self.horizon + 1, self.chains
        cost, _ = chains.tree(seconds, *self._snapped(self.origins, lambda f: 1.0 - f, seconds, chains.head),
                              reverse=False, limit=limit)
        return chains.spread_on(cost, slowness, limit) - CLOCK_S

    def _left(self, seconds, slowness):
        limit, chains = self.horizon + 1, self.chains
        cost, _ = chains.tree(seconds, *self._snapped(self.destinations, lambda f: f, seconds, chains.tail),
                              reverse=True, limit=limit)
        return chains.spread_back(cost, slowness, limit=limit) * SAFETY - CLOCK_S

    def _best(self, table, enter, leave, closed):
        c = self.conditions
        enter, leave = np.where(closed, 0.0, enter), np.where(closed, 0.0, leave)
        return c.best(table, self.chains.group, c.slot(self.departs + enter), c.slot(self.departs + leave))

    def _slowness(self, enter, leave, closed):
        inverse = self._best(self.conditions.inverse, enter, leave, closed)
        return self.conditions.slowness(inverse, self.speed)

    def _price(self, enter, leave, closed):
        """``(least exposure per second, least seconds)`` per road; the minimum of
        each over the window, so their product bounds the exposure.

        With fog risk on free-flow seconds (``risk_basis="distance"``) the
        exposure is the rate times the free-flow seconds, so the rate is
        divided by the least slowness: their product is then exactly that."""
        rate = self._best(self.conditions.rate, enter, leave, closed)
        slowness = self._slowness(enter, leave, closed)
        if self.by_distance:
            rate = rate / slowness
        seconds = self.free * slowness - TICK_S * self.chains.roads
        return rate, np.maximum(seconds, 0.0)

    def band(self, arrival: float):
        """``(rate, seconds, closed, latest)`` for routes arriving by ``arrival``."""
        known = self._bands.get(arrival)
        if known is None:
            tail, head = self.chains.tail, self.chains.head
            enter = self.reach[tail]
            # Destination roads are left at the destination, part of the way along.
            leave = arrival - self.left[head]
            ends = [self.chains.chain[self.arrays.edge_index[s.edge_id]] for s in self.destinations]
            leave[ends] = arrival
            closed = ~self.open | ~(enter <= leave + 2 * CLOCK_S)
            rate, seconds = self._price(enter, leave, closed)
            left = self._left(np.where(closed, np.inf, seconds),
                              np.where(closed, np.inf, seconds / np.maximum(self.free, 1e-12)))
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
            enter = self.reach[self.chains.tail]
            closed = ~self.open | ~np.isfinite(enter)
            rate, seconds = self._price(enter, enter, closed)
            self._early = (rate, seconds, closed)
        return self._early
