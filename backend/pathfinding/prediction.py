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
    ):
        """``linear``: ``exposure_of`` is proportional to the seconds driven,
        which lets ``prepare`` derive ``exposure_floor`` from the forecast."""
        if spacing_m <= 0 or cell_deg <= 0 or slot_s <= 0 or block_cells < 1 or block_slots < 1:
            raise ValueError("invalid lattice settings")
        self.provider, self.exposure_of, self.units = provider, exposure_of, units
        self.spacing_m, self.cell_deg, self.slot_s = spacing_m, cell_deg, slot_s
        self.block_cells, self.block_slots, self.batch_limit = block_cells, block_slots, batch_limit
        self.cache_limit = cache_limit
        self._coverage = coverage if coverage is not None else _provider_coverage(provider)
        version = getattr(provider, "version", None)
        self.source = f"prediction:{getattr(provider, 'source', type(provider).__name__)}" + (
            f"@{version}" if version else "")
        self._cache: dict[tuple[int, int, int], FogPrediction | None] = {}
        self._samples: dict = {}  # (edge id, start, end) -> cells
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

    def prepare(self, graph, start: datetime, end: datetime) -> None:
        """Load the forecast for every road in ``graph`` over [start, end].

        Only for providers with their own ``prefetch``; others answer blocks
        on demand. Afterwards coverage is limited to the loaded period, so a
        search can neither leave it nor trigger another download.
        """
        load = getattr(self.provider, "prefetch", None)
        if not callable(load):
            return
        covered = self._coverage or (start, end)
        first, last = max(start, covered[0]), min(end, covered[1])
        if last <= first:
            return  # wholly outside the forecast: every traversal is outside_horizon
        cells = graph_cells(graph, self.cell_deg)
        load([Coordinate((i + 0.5) * self.cell_deg, (j + 0.5) * self.cell_deg) for i, j in cells], first, last)
        self._coverage = (first, last)
        slots = range(math.floor((first - EPOCH).total_seconds() / self.slot_s),
                      math.floor((last - EPOCH).total_seconds() / self.slot_s) + 1)
        self._fetch([(i, j, s) for i, j in cells for s in slots])
        if self.linear:
            rates = [self.exposure_of(p, 1.0) for p in self._cache.values() if p is not None]
            # The margin keeps rounding in summed exposures above the bound.
            self.exposure_floor = min((r for r in rates if r is not None), default=0.0) * (1 - 1e-9)
        self.loaded = True

    def best_conditions(self, cells, first_slot: int, last_slot: int) -> tuple[float, float | None]:
        """``(least exposure per second, highest visibility)`` forecast in
        ``cells`` during those slots, for lower bounds. Anything unknown counts
        as no exposure and unknown visibility (``None``). Never downloads."""
        rate, visibility = math.inf, 0.0
        for cell in cells:
            for slot in range(first_slot, last_slot + 1):
                p = self._cache.get((*cell, slot))
                known = p is not None and p.status == "ok"
                r = self.exposure_of(p, 1.0) if known and self.linear else None
                rate = min(rate, 0.0 if r is None else r)
                if not known or p.visibility_m is None:
                    visibility = None
                elif visibility is not None:
                    visibility = max(visibility, p.visibility_m)
        return (rate if math.isfinite(rate) else 0.0), visibility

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

    def _sampled(self, edge: RoadEdge, a: float, b: float) -> tuple:
        """Cells at the midpoints of equal parts of the road from ``a`` to ``b``."""
        key = (edge.id, a, b)
        cells = self._samples.get(key)
        if cells is None:
            samples = max(1, math.ceil((b - a) * edge.length_m / self.spacing_m))
            profile = edge_profile(edge.geometry)
            cells = self._samples[key] = tuple(
                self.cell_of(point_at(edge.geometry, profile, a + (k + 0.5) / samples * (b - a)))
                for k in range(samples))
        return cells

    # --- ExposureEvaluator ---

    def evaluate(self, edge: RoadEdge, entry_time: datetime, exit_time: datetime,
                 start_fraction: float = 0.0, end_fraction: float = 1.0) -> ExposureEstimate:
        if entry_time.utcoffset() is None or exit_time.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")
        if exit_time < entry_time or not 0 <= start_fraction <= end_fraction <= 1:
            raise ValueError("invalid traversal interval")
        if self._coverage and (entry_time < self._coverage[0] or exit_time > self._coverage[1]):
            return ExposureEstimate(None, "outside_horizon", self.units, self.source)
        cells = self._sampled(edge, start_fraction, end_fraction)
        samples = len(cells)
        duration = (exit_time - entry_time).total_seconds()
        total = 0.0
        entered, span = entry_time - EPOCH, exit_time - entry_time
        for k, (i, j) in enumerate(cells):
            when = entered + span * ((k + 0.5) / samples)
            prediction = self._lookup((i, j, math.floor(when.total_seconds() / self.slot_s)))
            cost = None if prediction is None else self.exposure_of(prediction, duration / samples)
            if cost is None:
                return ExposureEstimate(None, "unavailable", self.units, self.source)
            total += cost
        return ExposureEstimate(total, "ok", self.units, self.source)


_cells: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # graph -> {cell_deg: cells}
_edge_cells: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()  # graph -> {cell_deg: {edge id: cells}}


def graph_cells(graph, cell_deg: float) -> list[tuple[int, int]]:
    """Every lattice cell a road in ``graph`` can touch, sorted.

    A straight piece of road stays inside the rectangle of cells spanned by its
    two ends, so taking that whole rectangle misses nothing. Cached with the graph.
    """
    known = _cells.setdefault(graph, {})
    if cell_deg not in known:
        _, starts, ends, _, _ = graph._segment_arrays()
        a = np.floor(starts / cell_deg).astype(int)
        b = np.floor(ends / cell_deg).astype(int)
        cells = {(int(i), int(j)) for i, j in np.unique(np.concatenate((a, b)), axis=0)}
        crossing = (a != b).any(axis=1)
        pairs = np.unique(np.concatenate((a[crossing], b[crossing]), axis=1), axis=0)
        for i0, j0, i1, j1 in pairs.tolist():
            cells.update((i, j) for i in range(min(i0, i1), max(i0, i1) + 1)
                         for j in range(min(j0, j1), max(j0, j1) + 1))
        known[cell_deg] = sorted(cells)
    return known[cell_deg]


def edge_cells(graph, cell_deg: float) -> dict:
    """Edge id -> every lattice cell that road can touch. Cached with the graph."""
    known = _edge_cells.setdefault(graph, {})
    if cell_deg not in known:
        ids, starts, ends, _, _ = graph._segment_arrays()
        a = np.floor(starts / cell_deg).astype(int).tolist()
        b = np.floor(ends / cell_deg).astype(int).tolist()
        shared: dict = {}  # equal tuples are stored once
        out: dict = {}
        for eid, (i0, j0), (i1, j1) in zip(ids, a, b):
            cells = out.get(eid)
            if i0 == i1 and j0 == j1:
                if cells is None:
                    cells = ((i0, j0),)
                elif (i0, j0) in cells:
                    continue
                else:
                    cells = tuple(sorted({*cells, (i0, j0)}))
            else:
                cells = tuple(sorted({*(cells or ()), *((i, j) for i in range(min(i0, i1), max(i0, i1) + 1)
                                                        for j in range(min(j0, j1), max(j0, j1) + 1))}))
            out[eid] = shared.setdefault(cells, cells)
        known[cell_deg] = out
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
