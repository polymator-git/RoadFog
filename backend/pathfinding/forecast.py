"""Contract between routing and fog prediction, plus deterministic mocks.

The prediction model, its spatial estimation and the meaning of "exposure"
belong to the fog-prediction work. Routing only consumes an
``ExposureEvaluator``. The proposed types below await that team's agreement.
Nothing here is a probability of fog or of an accident.
"""

import math
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Protocol, Sequence

from .geo import edge_profile, haversine_m, point_at
from .schemas import Coordinate, RoadEdge

ExposureStatus = Literal["ok", "unavailable", "outside_horizon"]


def _require_aware(*times: datetime) -> None:
    for t in times:
        if t.utcoffset() is None:
            raise ValueError("timestamps must be timezone-aware")


@dataclass(frozen=True)
class PredictionQuery:
    lat: float
    lon: float
    time: datetime

    def __post_init__(self):
        _require_aware(self.time)


@dataclass(frozen=True)
class FogPrediction:
    valid_time: datetime
    source: str
    probability: float | None = None  # only once calibrated
    risk_score: float | None = None  # heuristic index 0..100; never a probability
    visibility_m: float | None = None
    satellite_features: dict | None = None  # satellite evidence behind risk_score, if any
    status: str = "ok"
    confidence: float | None = None
    coverage: str | None = None
    cloud_cover_percent: float | None = None  # total cloud cover, for the map; routing ignores it

    def __post_init__(self):
        _require_aware(self.valid_time)
        if self.probability is not None and not 0 <= self.probability <= 1:
            raise ValueError("probability must be within [0, 1]")
        if self.risk_score is not None and not 0 <= self.risk_score <= 100:
            raise ValueError("risk_score must be within [0, 100]")
        if self.visibility_m is not None and not 0 <= self.visibility_m < math.inf:
            raise ValueError("visibility_m must be finite and nonnegative")


class FogPredictionProvider(Protocol):
    def predict_batch(self, queries: Sequence[PredictionQuery]) -> Sequence[FogPrediction]: ...


@dataclass(frozen=True)
class ExposureEstimate:
    """Additive, nonnegative cost for one edge traversal.

    ``cost`` is ``None`` whenever ``status`` is not ``"ok"``: missing data is
    never reported as zero exposure.
    """

    cost: float | None
    status: ExposureStatus
    units: str
    source: str
    uncertainty: float | None = None

    def __post_init__(self):
        if self.status == "ok":
            if self.cost is None or not 0 <= self.cost < math.inf:
                raise ValueError("an ok estimate needs a finite nonnegative cost")
        elif self.cost is not None:
            raise ValueError("unavailable estimates carry no cost")


class ExposureEvaluator(Protocol):
    """Optional members, read with ``getattr``:

    ``time_invariant`` (bool)
        estimates never depend on the clock (lets searches merge labels);
    ``synthetic`` (bool)
        test or demo data, not a forecast (the API flags it in responses);
    ``coverage()`` -> ``(start, end)`` or ``None``
        the period the forecast is valid for (aware datetimes); ``None``
        means unbounded. Departure optimisation never recommends a trip
        outside it.
    ``prepare(graph, start, end)``
        called once per loaded corridor, before any search: load every
        forecast the searches may need, so that none waits on the network;
    ``exposure_floor`` (float)
        a rate no known traversal can beat: cost >= floor x seconds. Searches
        use it to tighten their lower bounds; 0 (the default) is always valid.
    """

    source: str
    units: str

    def evaluate(
        self,
        edge: RoadEdge,
        entry_time: datetime,
        exit_time: datetime,
        start_fraction: float = 0.0,
        end_fraction: float = 1.0,
    ) -> ExposureEstimate:
        """Exposure while driving ``edge`` from ``start_fraction`` to ``end_fraction``."""
        ...


# --- Deterministic synthetic evaluators (for tests and development only) ---

SYNTHETIC_UNITS = "synthetic fog-seconds"


@dataclass(frozen=True)
class FogZone:
    """Circular synthetic fog, active over [start, end) (``None``: unbounded)."""

    center: Coordinate
    radius_m: float
    intensity: float = 1.0
    start: datetime | None = None
    end: datetime | None = None

    def __post_init__(self):
        _require_aware(*(t for t in (self.start, self.end) if t is not None))
        if self.radius_m <= 0 or self.intensity < 0:
            raise ValueError("invalid fog zone")

    def intensity_at(self, point: Coordinate, time: datetime) -> float:
        if self.start is not None and time < self.start:
            return 0.0
        if self.end is not None and time >= self.end:
            return 0.0
        return self.intensity if haversine_m(point, self.center) <= self.radius_m else 0.0


class SyntheticFogExposure:
    """Exposure = sum of intensity x seconds over samples along the edge.

    Each sample stands for a stretch of at most ``spacing_m`` and the time the
    vehicle spends on it (constant speed within an edge). ``gaps`` are areas
    with no forecast; ``horizon`` bounds forecast validity in time.
    """

    source = "synthetic-mock"
    units = SYNTHETIC_UNITS
    synthetic = True  # never a forecast; the API flags every response that uses it

    def __init__(
        self,
        zones: Sequence[FogZone] = (),
        *,
        horizon: tuple[datetime, datetime] | None = None,
        gaps: Sequence[tuple[Coordinate, float]] = (),
        spacing_m: float = 50.0,
    ):
        if horizon is not None:
            _require_aware(*horizon)
        if spacing_m <= 0:
            raise ValueError("spacing must be positive")
        self.zones, self.horizon, self.gaps, self.spacing_m = tuple(zones), horizon, tuple(gaps), spacing_m
        # Conservative lat/lon boxes around each zone and gap, for culling.
        self._zone_boxes = [_circle_box(z.center, z.radius_m) for z in self.zones]
        self._gap_boxes = [_circle_box(c, r) for c, r in self.gaps]
        self._edges: dict = {}  # id(geometry) -> (geometry, profile, near zone indices, near gaps)

    def _edge_info(self, edge):
        """Profile and nearby zones/gaps of an edge, cached by geometry identity."""
        info = self._edges.get(id(edge.geometry))
        if info is not None and info[0] is edge.geometry:
            return info
        lats = [p.lat for p in edge.geometry]
        lons = [p.lon for p in edge.geometry]
        box = (min(lats), max(lats), min(lons), max(lons))
        zones = tuple(i for i, b in enumerate(self._zone_boxes) if _overlap(b, box))
        gaps = tuple(self.gaps[i] for i, b in enumerate(self._gap_boxes) if _overlap(b, box))
        info = (edge.geometry, edge_profile(edge.geometry), zones, gaps)
        if len(self._edges) > 2_000_000:
            self._edges.clear()
        self._edges[id(edge.geometry)] = info
        return info

    @property
    def time_invariant(self) -> bool:
        """Estimates depend only on where, never on when (no time windows, no horizon)."""
        return self.horizon is None and all(z.start is None and z.end is None for z in self.zones)

    def coverage(self) -> tuple[datetime, datetime] | None:
        return self.horizon

    def _estimate(self, cost, status="ok") -> ExposureEstimate:
        return ExposureEstimate(cost, status, self.units, self.source)

    def evaluate(self, edge, entry_time, exit_time, start_fraction=0.0, end_fraction=1.0):
        _require_aware(entry_time, exit_time)
        if exit_time < entry_time or not 0 <= start_fraction <= end_fraction <= 1:
            raise ValueError("invalid traversal interval")
        if self.horizon and (entry_time < self.horizon[0] or exit_time > self.horizon[1]):
            return self._estimate(None, "outside_horizon")

        _, profile, near, gaps = self._edge_info(edge)
        if not near and not gaps:
            return self._estimate(0.0)  # no zone or gap can reach this edge
        zones = [self.zones[k] for k in near]
        covered_m = (end_fraction - start_fraction) * edge.length_m
        samples = max(1, math.ceil(covered_m / self.spacing_m))
        duration = (exit_time - entry_time).total_seconds()
        total = 0.0
        for i in range(samples):
            share = (i + 0.5) / samples
            point = point_at(edge.geometry, profile, start_fraction + share * (end_fraction - start_fraction))
            if any(haversine_m(point, c) <= r for c, r in gaps):
                return self._estimate(None, "unavailable")
            moment = entry_time + (exit_time - entry_time) * share
            total += sum(z.intensity_at(point, moment) for z in zones) * duration / samples
        return self._estimate(total)


def _circle_box(center: Coordinate, radius_m: float) -> tuple[float, float, float, float]:
    """A lat/lon box holding every point within ``radius_m`` of ``center`` (10% slack)."""
    from .geo import METRES_PER_DEGREE
    dlat = 1.1 * radius_m / METRES_PER_DEGREE + 1e-9
    edge_lat = min(89.9, abs(center.lat) + dlat)
    dlon = 1.1 * radius_m / (METRES_PER_DEGREE * math.cos(math.radians(edge_lat))) + 1e-9
    if edge_lat >= 89.9 or dlon >= 180:
        return (center.lat - dlat, center.lat + dlat, -540.0, 540.0)
    return (center.lat - dlat, center.lat + dlat, center.lon - dlon, center.lon + dlon)


def _overlap(a, b) -> bool:
    return a[0] <= b[1] and b[0] <= a[1] and a[2] <= b[3] and b[2] <= a[3]


class ClearExposure(SyntheticFogExposure):
    """No fog anywhere, at any time (still honours a horizon if given)."""

    def __init__(self, *, horizon=None):
        super().__init__((), horizon=horizon)
