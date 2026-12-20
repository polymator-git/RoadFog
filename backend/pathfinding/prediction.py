"""Exposure from a ``FogPredictionProvider``: batched, cached point forecasts.

This adapter is plumbing, not fog science. It decides *where and when* to ask
the provider and how to batch and cache the answers; the provider (the fog
team's model) decides what the forecast is, and ``exposure_of`` (also theirs
to agree) turns one forecast into exposure for a stretch of driving.

Queries are snapped to a lattice so neighbouring roads and nearby times share
one prediction:

- space: cells of ``cell_deg`` degrees (default 0.005, about 500 m), queried
  at the cell centre;
- time: slots of ``slot_s`` seconds (default 900), queried at the slot start.

So the evaluator sees the provider's field sampled on that lattice. Choose
the lattice to match the model's real resolution: finer than the model
gains nothing, coarser loses detail. Searches never call the provider
directly for one point: a cache miss fetches a block of ``block_cells`` x
``block_cells`` cells over ``block_slots`` slots in one ``predict_batch``,
and ``prefetch`` can load a corridor up front. A provider with its own
``prefetch(points, start, end)`` (one that has to go to the network) is asked
for the whole corridor once, before any search (``prepare``). Missing, failed or
out-of-coverage predictions make the traversal's exposure unknown, never zero.
"""

import math
import weakref
from datetime import datetime, timedelta, timezone
from typing import Callable, Sequence

import numpy as np

from .forecast import ExposureEstimate, FogPrediction, FogPredictionProvider, PredictionQuery
from .geo import edge_profile, point_at
from .schemas import Coordinate, RoadEdge

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

PLACEHOLDER_UNITS = "provisional probability-weighted seconds"


def probability_seconds(prediction: FogPrediction, seconds: float) -> float | None:
    """PLACEHOLDER aggregation pending agreement with the fog team:
    fog probability times seconds driven. ``None`` (unknown) without a probability."""
    if prediction.status != "ok" or prediction.probability is None:
        return None
    return prediction.probability * seconds


class PredictionExposureEvaluator:
    """``ExposureEvaluator`` backed by a ``FogPredictionProvider``.

    ``synthetic`` follows the provider's own ``synthetic`` attribute."""

    time_invariant = False

    @property
    def synthetic(self) -> bool:
        return bool(getattr(self.provider, "synthetic", False))

    def __init__(
        self,
        provider: FogPredictionProvider,
        *,
        exposure_of: Callable[[FogPrediction, float], float | None] = probability_seconds,
        units: str = PLACEHOLDER_UNITS,
        spacing_m: float = 250.0,
        cell_deg: float = 0.005,
        slot_s: float = 900.0,
        block_cells: int = 8,
        block_slots: int = 8,
        batch_limit: int = 20_000,
        cache_limit: int = 2_000_000,
        coverage: tuple[datetime, datetime] | None = None,
        linear: bool = False,
        max_cells: int | None = None,
    ):
        """``linear``: ``exposure_of`` is proportional to the seconds driven,
        which lets ``prepare`` derive ``exposure_floor`` from the forecast.
        ``max_cells``: most places ``prepare`` may ask about. A larger corridor is
        sampled on a coarser lattice (3, 5, ... times ``cell_deg``): a drive across a
        country would otherwise use up a forecast service's allowance."""
        if spacing_m <= 0 or cell_deg <= 0 or slot_s <= 0 or block_cells < 1 or block_slots < 1:
            raise ValueError("invalid lattice settings")
        self.provider, self.exposure_of, self.units = provider, exposure_of, units
        self.spacing_m, self.cell_deg, self.slot_s = spacing_m, cell_deg, slot_s
        self.block_cells, self.block_slots, self.batch_limit = block_cells, block_slots, batch_limit
        self.cache_limit, self.max_cells, self._finest = cache_limit, max_cells, cell_deg
        self._coverage = coverage if coverage is not None else _provider_coverage(provider)
        version = getattr(provider, "version", None)
        self.source = f"prediction:{getattr(provider, 'source', type(provider).__name__)}" + (
            f"@{version}" if version else "")
        self._cache: dict[tuple[int, int, int], FogPrediction | None] = {}
        self._samples: dict = {}  # (edge id, start, end) -> cells
        self._touched = EMPTY_CELLS  # every cell each road can touch, once prepared
        self.touched_in = None    # the graph that belongs to
        self._whole: dict = {}    # edge id -> cells of the samples of the whole road
        self._rates: dict = {}    # (cell, slot) -> exposure per second, see ``cost_between``
        self.linear, self.exposure_floor, self.loaded = linear, 0.0, False
        self.stats = {"batches": 0, "queries": 0, "hits": 0, "misses": 0}

    def coverage(self) -> tuple[datetime, datetime] | None:
        return self._coverage

    # --- lattice ---

    def cell_of(self, point: Coordinate) -> tuple[int, int]:
        return (math.floor(point.lat / self.cell_deg), math.floor(point.lon / self.cell_deg))

    def _key(self, point: Coordinate, when: datetime) -> tuple[int, int, int]:
        return (*self.cell_of(point), math.floor((when - EPOCH).total_seconds() / self.slot_s))

    def _query(self, key) -> PredictionQuery:
        i, j, slot = key
        when = EPOCH + timedelta(seconds=slot * self.slot_s)
        if self._coverage:
            # A slot straddling the coverage start would otherwise be queried
            # before the forecast begins, making valid traversals unknown.
            when = min(max(when, self._coverage[0]), self._coverage[1])
        return PredictionQuery((i + 0.5) * self.cell_deg, (j + 0.5) * self.cell_deg, when)

    def _fetch(self, keys: Sequence[tuple[int, int, int]]) -> None:
        keys = [k for k in dict.fromkeys(keys) if k not in self._cache]
        for start in range(0, len(keys), self.batch_limit):
            chunk = keys[start:start + self.batch_limit]
            try:
                answers = list(self.provider.predict_batch([self._query(k) for k in chunk]))
            except Exception:  # a failing provider means unknown exposure, not zero
                answers = [None] * len(chunk)
            if len(answers) != len(chunk):
                answers = [None] * len(chunk)
            self.stats["batches"] += 1
            self.stats["queries"] += len(chunk)
            if len(self._cache) + len(chunk) > self.cache_limit:
                self._cache.clear()
            for k, a in zip(chunk, answers):
                self._cache[k] = a

    def _block(self, key) -> list:
        i, j, slot = key
        b, s = self.block_cells, self.block_slots
        i0, j0 = i - i % b, j - j % b
        return [(i0 + x, j0 + y, slot + z) for x in range(b) for y in range(b) for z in range(s)]

    def prefetch(self, points: Sequence[Coordinate], start: datetime, end: datetime) -> int:
        """Load predictions for every cell holding one of ``points`` over [start, end]."""
        slots = range(self._key(points[0], start)[2], self._key(points[0], end)[2] + 1) if points else ()
        cells = {self._key(p, start)[:2] for p in points}
        keys = [(i, j, s) for i, j in sorted(cells) for s in slots]
        before = self.stats["queries"]
        self._fetch(keys)
        return self.stats["queries"] - before

    def freshness(self) -> dict | None:
        """The provider's account of how old the loaded forecast is, if it gives one."""
        ask = getattr(self.provider, "freshness", None)
        if ask is None or not self.loaded or self.touched_in is None:
            return None
        return ask(self._centres(graph_cells(self.touched_in, self.cell_deg)), *self._coverage)

    def _centres(self, cells) -> list[Coordinate]:
        return [Coordinate((i + 0.5) * self.cell_deg, (j + 0.5) * self.cell_deg) for i, j in cells]

    def prepare(self, graph, start: datetime, end: datetime, *, stop: Callable[[], bool] | None = None,
                timeout_s: float = math.inf) -> None:
        """Load the forecast for every road in ``graph`` over [start, end].

        Only for providers with their own ``prefetch``; others answer blocks
        on demand. Afterwards coverage is limited to the loaded period, so a
        search can neither leave it nor trigger another download. ``stop`` and
        ``timeout_s`` end a slow download early, with the forecast unknown.
        """
        load = getattr(self.provider, "prefetch", None)
        if not callable(load):
            return
        covered = self._coverage or (start, end)
        first, last = max(start, covered[0]), min(end, covered[1])
        if last <= first:
            return  # wholly outside the forecast: every traversal is outside_horizon
        cells = self._fit_lattice(graph)
        self._touched, self.touched_in = edge_cells(graph, self.cell_deg), graph
        self._whole = graph.keep("samples", (self.cell_deg, self.spacing_m), dict)
        self._rates.clear()
        limits = {}
        if getattr(self.provider, "interruptible", False):
            limits = {"stop": stop or (lambda: False), "timeout_s": timeout_s}
        load(self._centres(cells), first, last, **limits)
        if stop is not None and stop():
            return
        self._coverage = (first, last)
        slots = range(math.floor((first - EPOCH).total_seconds() / self.slot_s),
                      math.floor((last - EPOCH).total_seconds() / self.slot_s) + 1)
        self._fetch([(i, j, s) for i, j in cells for s in slots])
        if self.linear:
            rates = [self.exposure_of(p, 1.0) for p in self._cache.values() if p is not None]
            # The margin keeps rounding in summed exposures above the bound.
            self.exposure_floor = min((r for r in rates if r is not None), default=0.0) * (1 - 1e-9)
        self.loaded = True

    def anticipate(self, lat: np.ndarray, lon: np.ndarray, start: datetime, end: datetime, *,
                   stop: Callable[[], bool] = lambda: False, timeout_s: float = math.inf) -> bool:
        """Start on the forecast ``prepare`` will want while the roads are still being
        read, from places spread over the corridor. ``prepare`` then asks only for the
        few cells this missed, and waits for the rest. Returns whether it asked.

        Does nothing where the guess may land on another lattice than the roads
        will (see ``max_cells``): those answers would be of no use."""
        if not (getattr(self.provider, "interruptible", False) and callable(getattr(self.provider, "prefetch", None))):
            return False
        covered = _provider_coverage(self.provider) or (start, end)
        first, last = max(start, covered[0]), min(end, covered[1])
        if last <= first or not len(lat):
            return False
        step = 1
        while True:
            cell_deg = self._finest if step == 1 else round(self._finest * step, 9)
            cells = np.unique(np.floor(np.column_stack((lat, lon)) / cell_deg).astype(np.int64), axis=0)
            if self.max_cells is None or len(cells) * GUESS_MARGIN <= self.max_cells:
                break
            if len(cells) <= self.max_cells * GUESS_MARGIN:
                return False
            step += 2
        self.provider.prefetch([Coordinate((i + 0.5) * cell_deg, (j + 0.5) * cell_deg) for i, j in cells.tolist()],
                               first, last, stop=stop, timeout_s=timeout_s)
        return True

    def _fit_lattice(self, graph) -> list[tuple[int, int]]:
        """Choose the finest lattice with at most ``max_cells`` cells on the roads. Odd
        steps keep the middle of a coarse cell in the middle of a fine one."""
        step = 1
        while True:
            cell_deg = self._finest if step == 1 else round(self._finest * step, 9)
            cells = graph_cells(graph, cell_deg)
            if self.max_cells is None or len(cells) <= self.max_cells:
                break
            step += 2
        if cell_deg != self.cell_deg:
            self.cell_deg = cell_deg
            for known in (self._cache, self._samples):
                known.clear()
        return cells

    def lattice(self, cells) -> tuple[int, np.ndarray, np.ndarray]:
        """``(first slot, exposure per second, visibility)`` of the loaded
        forecast, one row per cell and one column per slot, for lower bounds.
        Anything unknown counts as no exposure and nan visibility. Never downloads."""
        slots = [key[2] for key in self._cache]
        first, count = min(slots, default=0), (max(slots) - min(slots) + 1 if slots else 1)
        rates, visibility = np.zeros((len(cells), count)), np.full((len(cells), count), np.nan)
        for row, cell in enumerate(cells):
            for column in range(count):
                p = self._cache.get((*cell, first + column))
                if p is None or p.status != "ok":
                    continue
                rate = self.exposure_of(p, 1.0) if self.linear else None
                rates[row, column] = 0.0 if rate is None else rate
                if p.visibility_m is not None:
                    visibility[row, column] = p.visibility_m
        return first, rates, visibility

    def knows(self, cell: tuple[int, int]) -> bool:
        """Whether the loaded forecast gives ``cell`` an exposure at any time. Never downloads."""
        slots = self._slots()
        return any((p := self._cache.get((*cell, s))) is not None and self.exposure_of(p, 1.0) is not None
                   for s in slots)

    def _slots(self) -> range:
        if self._coverage is None:
            return range(0)
        first, last = (math.floor((t - EPOCH).total_seconds() / self.slot_s) for t in self._coverage)
        return range(first, last + 1)

    def visibility_in(self, cell: tuple[int, int], slot: int) -> float | None:
        """Forecast visibility (m) in one lattice cell and time slot, if known."""
        if self._coverage:
            begins = EPOCH + timedelta(seconds=slot * self.slot_s)
            if begins > self._coverage[1] or begins + timedelta(seconds=self.slot_s) <= self._coverage[0]:
                return None
        prediction = self._lookup((*cell, slot))
        return prediction.visibility_m if prediction is not None and prediction.status == "ok" else None

    def prediction(self, point: Coordinate, when: datetime) -> FogPrediction | None:
        return self._lookup(self._key(point, when))

    def _lookup(self, key: tuple[int, int, int]) -> FogPrediction | None:
        if key in self._cache:
            self.stats["hits"] += 1
        else:
            self.stats["misses"] += 1
            self._fetch(self._block(key))
        return self._cache.get(key)

    def only_cell(self, edge: RoadEdge) -> tuple[int, int] | None:
        """The cell that holds the whole road, if one is known to."""
        cells = self._touched.get(edge.id)
        return cells[0] if cells is not None and len(cells) == 1 else None

    def _sampled(self, edge: RoadEdge, a: float, b: float) -> tuple:
        """Cells at the midpoints of equal parts of the road from ``a`` to ``b``."""
        known, key = (self._whole, edge.id) if a == 0.0 and b == 1.0 else (self._samples, (edge.id, a, b))
        cells = known.get(key)
        if cells is None:
            samples = max(1, math.ceil((b - a) * edge.length_m / self.spacing_m))
            only = self.only_cell(edge)
            if only is not None:
                cells = known[key] = (only,) * samples
                return cells
            profile = edge_profile(edge.geometry)
            cells = known[key] = tuple(
                self.cell_of(point_at(edge.geometry, profile, a + (k + 0.5) / samples * (b - a)))
                for k in range(samples))
        return cells

    # --- ExposureEvaluator ---

    def evaluate(self, edge: RoadEdge, entry_time: datetime, exit_time: datetime,
                 start_fraction: float = 0.0, end_fraction: float = 1.0, *,
                 weight_s: float | None = None) -> ExposureEstimate:
        cost, status = self.cost_between(edge, entry_time, exit_time, start_fraction, end_fraction, weight_s)
        return ExposureEstimate(cost, status, self.units, self.source)

    def rate_at(self, cell: tuple[int, int], slot: int) -> float | None:
        """Exposure per second in one cell and slot, if known (``linear`` only)."""
        prediction = self._lookup((*cell, slot))
        if prediction is None:
            return None  # not kept: a failed download may be retried
        rate = self._rates[cell, slot] = self.exposure_of(prediction, 1.0)
        return rate

    def cost_between(self, edge: RoadEdge, entry_time: datetime, exit_time: datetime,
                     a: float = 0.0, b: float = 1.0, weight_s: float | None = None) -> tuple[float | None, str]:
        """``evaluate`` as a plain ``(cost, status)``, for the inner loop of a search.

        The forecast is read at the times the stretch is driven (between the
        entry and exit times). ``weight_s``: the seconds exposure is counted on,
        when not the seconds driven (``VisibilityTravelTime.risk_basis``)."""
        if entry_time.tzinfo is None or exit_time.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        if exit_time < entry_time or not 0 <= a <= b <= 1:
            raise ValueError("invalid traversal interval")
        covered = self._coverage
        if covered and (entry_time < covered[0] or exit_time > covered[1]):
            return None, "outside_horizon"
        cells = self._sampled(edge, a, b)
        samples, slot_s = len(cells), self.slot_s
        entered, duration = (entry_time - EPOCH).total_seconds(), (exit_time - entry_time).total_seconds()
        share = (duration if weight_s is None else weight_s) / samples
        total = 0.0
        for k, cell in enumerate(cells):
            slot = math.floor((entered + duration * ((k + 0.5) / samples)) / slot_s)
            if self.linear:
                rate = self._rates.get((cell, slot), _UNSEEN)
                if rate is _UNSEEN:
                    rate = self.rate_at(cell, slot)
                cost = None if rate is None else rate * share
            else:
                prediction = self._lookup((*cell, slot))
                cost = None if prediction is None else self.exposure_of(prediction, share)
            if cost is None:
                return None, "unavailable"
            total += cost
        return total, "ok"


GUESS_MARGIN = 1.3  # the roads of a corridor touch at most this many times the cells guessed, and no fewer than 1/1.3
_UNSEEN = object()
_cells: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # graph -> {cell_deg: cells}
_edge_cells: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # graph -> {cell_deg: EdgeCells}


def graph_cells(graph, cell_deg: float) -> list[tuple[int, int]]:
    """Every lattice cell a road in ``graph`` can touch, sorted. Cached with the graph."""
    known = _cells.setdefault(graph, {})
    if cell_deg not in known:
        known[cell_deg] = sorted({cell for cells in edge_cells(graph, cell_deg).sets for cell in cells})
    return known[cell_deg]


class EdgeCells:
    """Which lattice cells each road can touch. Roads touching the same ones form a group."""

    def __init__(self, numbers: dict, group: np.ndarray, sets: list[tuple]):
        self._numbers, self.group, self.sets = numbers, group, sets

    def get(self, edge_id) -> tuple | None:
        number = self._numbers.get(edge_id)
        return None if number is None else self.sets[self.group[number]]


EMPTY_CELLS = EdgeCells({}, np.zeros(0, np.int64), [])


def edge_cells(graph, cell_deg: float) -> EdgeCells:
    """Every lattice cell each road can touch. Cached with the graph.

    A straight piece of road stays inside the rectangle of cells spanned by its
    two ends, so taking that whole rectangle misses nothing.
    """
    known = _edge_cells.setdefault(graph, {})
    if cell_deg not in known:
        lines = graph.lines()
        first = lines.first[:-1]
        a = np.floor(lines.starts / cell_deg).astype(np.int64)
        b = np.floor(lines.ends / cell_deg).astype(np.int64)
        group, sets = np.zeros(len(first), np.int64), []
        if len(first):
            home = a[first]
            stays = ((a == np.repeat(home, np.diff(lines.first), axis=0)) & (a == b)).all(axis=1)
            alone = np.logical_and.reduceat(stays, first)
            single, group[alone] = np.unique(home[alone], axis=0, return_inverse=True)
            sets = [((i, j),) for i, j in single.tolist()]
            numbers: dict = {}
            for k in np.flatnonzero(~alone).tolist():
                pieces = slice(lines.first[k], lines.first[k + 1])
                touched = set()
                for (i0, j0), (i1, j1) in zip(a[pieces].tolist(), b[pieces].tolist()):
                    touched.update((i, j) for i in range(min(i0, i1), max(i0, i1) + 1)
                                   for j in range(min(j0, j1), max(j0, j1) + 1))
                cells = tuple(sorted(touched))
                if cells not in numbers:
                    numbers[cells] = len(sets)
                    sets.append(cells)
                group[k] = numbers[cells]
        known[cell_deg] = EdgeCells(graph.edge_numbers(), group[lines.line], sets)
    return known[cell_deg]


def _provider_coverage(provider) -> tuple[datetime, datetime] | None:
    get = getattr(provider, "coverage", None)
    return get() if callable(get) else None


class MockFogProvider:
    """Deterministic SYNTHETIC forecast for development and tests; not a model.

    Fog probability is the strongest of a few circular patches, each with a
    fixed peak probability, active over its own time window. Coverage is
    ``[issued, issued + lead]``; queries outside it get status
    ``outside_horizon``. Counts batches and queries.
    """

    source = "mock-fog-provider"
    version = "0"
    synthetic = True  # never a forecast; the API flags every response that uses it

    def __init__(self, patches: Sequence[tuple[Coordinate, float, float, datetime | None, datetime | None]],
                 issued: datetime, lead: timedelta = timedelta(hours=24), *, gaps=()):
        if issued.utcoffset() is None:
            raise ValueError("issued must be timezone-aware")
        self.patches, self.issued, self.lead, self.gaps = tuple(patches), issued, lead, tuple(gaps)
        self.batches = self.queries = 0

    def coverage(self) -> tuple[datetime, datetime]:
        return (self.issued, self.issued + self.lead)

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        from .geo import haversine_m
        self.batches += 1
        self.queries += len(queries)
        out = []
        end = self.issued + self.lead
        for q in queries:
            point = Coordinate(q.lat, q.lon)
            if not self.issued <= q.time <= end:
                out.append(FogPrediction(q.time, self.source, status="outside_horizon"))
                continue
            if any(haversine_m(point, c) <= r for c, r in self.gaps):
                out.append(FogPrediction(q.time, self.source, status="unavailable"))
                continue
            p = 0.0
            for centre, radius, peak, start, stop in self.patches:
                if (start is None or q.time >= start) and (stop is None or q.time < stop):
                    if haversine_m(point, centre) <= radius:
                        p = max(p, peak)
            out.append(FogPrediction(q.time, self.source, probability=p, coverage="synthetic"))
        return out
