"""Edge traversal durations (seconds). Clock time lives in ``evaluation``.

The default provider gives free-flow estimates from OSM speed limits or
per-class defaults. It has no traffic data, so its ETAs are estimates.
"""

import math
import re
from datetime import datetime, timedelta
from typing import Mapping, Protocol

from .osm import base_class
from .schemas import RoadEdge
from .geo import edge_profile, point_at
from .speed import VisibilitySpeedModel, VisibilitySpeedResult

# Free-flow assumptions by road class, km/h. Placeholders, not calibrated for
# any country; regions may override them (``regions.toml``).
DEFAULT_SPEEDS_KPH = {
    "motorway": 80.0, "trunk": 60.0, "primary": 50.0, "secondary": 40.0,
    "tertiary": 35.0, "unclassified": 25.0, "residential": 20.0,
    "living_street": 10.0, "service": 15.0, "road": 20.0,
}
LINK_FACTOR = 0.7  # *_link ramps relative to their parent class
MPH = 1.609344


class TravelTimeProvider(Protocol):
    source: str
    max_speed_mps: float  # upper bound on any speed it returns (for A* bounds)

    def traversal_seconds(self, edge: RoadEdge, entry_time: datetime, fraction: float = 1.0) -> float:
        """Seconds to drive ``fraction`` of ``edge`` when entering at ``entry_time``."""
        ...


def parse_maxspeed(raw: object) -> float | None:
    """km/h from an OSM ``maxspeed`` value; ``None`` if not numeric.

    Several values (``"60;80"``) give the lowest. Zone codes such as
    ``IN:urban``, ``none``, ``signals`` and ``walk`` give ``None``.
    """
    if raw is None:
        return None
    speeds = []
    for part in str(raw).split(";"):
        match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(km/h|kmh|kph|mph)?\s*", part.lower())
        if match:
            value = float(match[1]) * (MPH if match[2] == "mph" else 1.0)
            if value > 0:
                speeds.append(value)
    return min(speeds) if speeds else None


class FreeFlowTravelTime:
    """Constant speed per edge: ``maxspeed * maxspeed_factor`` or a class default."""

    source = "free_flow_estimate"
    time_invariant = True  # durations ignore entry time

    def __init__(
        self,
        speeds_kph: Mapping[str, float] | None = None,
        *,
        maxspeed_factor: float = 0.85,
        min_kph: float = 5.0,
        max_kph: float = 120.0,
    ):
        self.speeds_kph = {**DEFAULT_SPEEDS_KPH, **(speeds_kph or {})}
        if not 0 < min_kph <= max_kph or not 0 < maxspeed_factor <= 1:
            raise ValueError("invalid speed bounds")
        if any(not 0 < s < math.inf for s in self.speeds_kph.values()):
            raise ValueError("speeds must be positive and finite")
        self.maxspeed_factor = maxspeed_factor
        self.min_kph, self.max_kph = min_kph, max_kph
        self.max_speed_mps = max_kph / 3.6

    def speed_kph(self, edge: RoadEdge) -> tuple[float, str]:
        """(speed, basis) where basis is ``"maxspeed"`` or ``"class_default"``."""
        legal = parse_maxspeed(edge.tags.get("maxspeed"))
        if legal is not None:
            speed, basis = legal * self.maxspeed_factor, "maxspeed"
        else:
            cls = base_class(edge.road_class)
            speed = self.speeds_kph.get(cls, self.speeds_kph["road"])
            if edge.road_class.endswith("_link"):
                speed *= LINK_FACTOR
            basis = "class_default"
        return min(max(speed, self.min_kph), self.max_kph), basis

    def traversal_seconds(self, edge: RoadEdge, entry_time: datetime, fraction: float = 1.0) -> float:
        if not 0 <= fraction <= 1:
            raise ValueError("fraction must be within [0, 1]")
        return fraction * edge.length_m / (self.speed_kph(edge)[0] / 3.6)


class SampledVisibilityTravelTime(FreeFlowTravelTime):
    """Travel time using multiple spatial visibility samples per edge."""

    source = "free_flow_visibility_sampled_estimate"
    time_invariant = False

    def __init__(self, prediction_provider, *, speed_model=None, max_sample_spacing_m=1_000.0, **kwargs):
        super().__init__(**kwargs)
        if max_sample_spacing_m <= 0:
            raise ValueError("max_sample_spacing_m must be positive")
        self.prediction_provider = prediction_provider
        self.speed_model = speed_model or VisibilitySpeedModel()
        self.max_sample_spacing_m = max_sample_spacing_m
        self.last_result: VisibilitySpeedResult | None = None

    def prefetch(self, graph, start: datetime, end: datetime) -> None:
        provider_prefetch = getattr(self.prediction_provider, "prefetch", None)
        if not callable(provider_prefetch):
            return
        from .schemas import Coordinate
        provider_prefetch([Coordinate(node.lat, node.lon) for node in graph.nodes.values()], start, end)

    def _samples(self, edge: RoadEdge, start_fraction=0.0, end_fraction=1.0):
        profile = edge_profile(edge.geometry)
        covered = max(0.0, end_fraction - start_fraction) * edge.length_m
        count = max(1, math.ceil(covered / self.max_sample_spacing_m))
        return [
            (start_fraction + (end_fraction - start_fraction) * i / count,
             point_at(edge.geometry, profile, start_fraction + (end_fraction - start_fraction) * i / count).lat,
             point_at(edge.geometry, profile, start_fraction + (end_fraction - start_fraction) * i / count).lon)
            for i in range(count + 1)
        ]

    def _visibility(self, lat, lon, when):
        from .forecast import PredictionQuery
        result = self.prediction_provider.predict_batch([PredictionQuery(lat, lon, when)])[0]
        return getattr(result, "visibility_m", None)

    def _visibility_batch(self, points, entry_time, base_speed_kph, length_m):
        """Fetch one forecast batch for the spatial intervals of an edge.

        The first-pass times use base speed. The traversal then applies the
        returned visibility values at the evolving interval times. Forecast
        providers cache/quantize time and space, so this bounded approximation
        avoids one HTTP call per road edge while retaining temporal ordering.
        """
        from .forecast import PredictionQuery
        elapsed = 0.0
        queries = []
        for left, right in zip(points, points[1:]):
            fraction = max(0.0, float(right[0]) - float(left[0]))
            lat = (float(left[1]) + float(right[1])) / 2
            lon = (float(left[2]) + float(right[2])) / 2
            queries.append(PredictionQuery(lat, lon, entry_time + timedelta(seconds=elapsed)))
            elapsed += length_m * fraction / (base_speed_kph / 3.6)
        predictions = self.prediction_provider.predict_batch(queries)
        return [getattr(value, "visibility_m", None) for value in predictions]

    def speed_kph(self, edge: RoadEdge, entry_time: datetime | None = None) -> tuple[float, str]:
        base, basis = super().speed_kph(edge)
        if entry_time is None:
            return base, basis
        samples = self._samples(edge)
        interval_speeds = []
        visibilities = self._visibility_batch(samples, entry_time, base, edge.length_m)
        for visibility in visibilities:
            interval_speeds.append(self.speed_model.effective_speed_kph(base, visibility)[0])
        # Harmonic mean is the length-weighted speed for equal-length samples;
        # the traversal method below remains authoritative when time changes.
        speed = len(interval_speeds) / sum(1.0 / value for value in interval_speeds)
        return speed, basis + ":visibility_sampled"

    def traversal_seconds(self, edge: RoadEdge, entry_time: datetime, fraction: float = 1.0) -> float:
        if not 0 <= fraction <= 1:
            raise ValueError("fraction must be within [0, 1]")
        base, _ = super().speed_kph(edge)
        samples = self._samples(edge, 0.0, fraction)
        visibilities = self._visibility_batch(samples, entry_time, base, edge.length_m)
        index = iter(visibilities)
        self.last_result = self.speed_model.traverse(
            edge.length_m * fraction, base, entry_time, samples,
            lambda _lat, _lon, _when: next(index, None),
        )
        return self.last_result.duration_s


class FifoEnvelopeTravelTime:
    """Apply a bounded FIFO closure to a time-dependent travel model.

    Forecast snapshots can otherwise create a later-arrival-is-earlier result.
    This wrapper samples the raw arrival function on a fixed grid, replaces it
    with its running maximum, and linearly interpolates that nondecreasing
    envelope. It is conservative and intentionally configurable; it is not a
    claim that the underlying forecast is exact.
    """

    time_invariant = False

    def __init__(self, base: TravelTimeProvider, *, grid_s: float = 900.0, horizon_s: float = 24 * 3600.0):
        if grid_s <= 0 or horizon_s < grid_s:
            raise ValueError("grid_s must be positive and horizon_s must be at least one grid step")
        self.base = base
        self.grid_s = float(grid_s)
        self.horizon_s = float(horizon_s)
        self.source = base.source + ":fifo_envelope"
        self.max_speed_mps = base.max_speed_mps
        self._cache: dict[tuple[object, float], tuple[tuple[float, float], ...]] = {}
        self._reference_epoch: float | None = None

    def speed_kph(self, edge: RoadEdge, entry_time: datetime | None = None):
        return self.base.speed_kph(edge, entry_time) if entry_time is not None else self.base.speed_kph(edge)

    def prefetch(self, graph, start: datetime, end: datetime) -> None:
        prefetch = getattr(self.base, "prefetch", None)
        if callable(prefetch):
            prefetch(graph, start, end)

    def _envelope(self, edge: RoadEdge, entry_time: datetime, fraction: float) -> tuple[tuple[float, float], ...]:
        if self._reference_epoch is None:
            self._reference_epoch = math.floor(entry_time.timestamp() / self.grid_s) * self.grid_s
        key = (edge.id, round(float(fraction), 8))
        if key in self._cache:
            return self._cache[key]
        # Cover one horizon before and after the first journey time. The
        # routing engine's departure window is bounded to 24 hours, so this
        # gives one fixed envelope for all departures in a plan.
        start = self._reference_epoch - self.horizon_s
        samples = []
        running = -math.inf
        count = int(round(2 * self.horizon_s / self.grid_s))
        for i in range(count + 1):
            t = start + i * self.grid_s
            when = datetime.fromtimestamp(t, tz=entry_time.tzinfo)
            raw = t + self.base.traversal_seconds(edge, when, fraction)
            running = max(running, raw)
            samples.append((t, running))
        result = tuple(samples)
        self._cache[key] = result
        return result

    @staticmethod
    def _interpolate(samples: tuple[tuple[float, float], ...], t: float) -> float:
        if t < samples[0][0] or t > samples[-1][0]:
            raise ValueError("entry_time is outside the FIFO envelope horizon")
        if t == samples[0][0]:
            return samples[0][1]
        if t == samples[-1][0]:
            return samples[-1][1]
        for left, right in zip(samples, samples[1:]):
            if left[0] <= t <= right[0]:
                span = right[0] - left[0]
                ratio = (t - left[0]) / span if span else 0.0
                return left[1] + ratio * (right[1] - left[1])
        return samples[-1][1]

    def traversal_seconds(self, edge: RoadEdge, entry_time: datetime, fraction: float = 1.0) -> float:
        if not 0 <= fraction <= 1:
            raise ValueError("fraction must be within [0, 1]")
        if fraction == 0:
            return 0.0
        t = entry_time.timestamp()
        arrival = self._interpolate(self._envelope(edge, entry_time, fraction), t)
        duration = arrival - t
        if duration > 0:
            return duration
        # Positive sub-microsecond partial edges can round to zero at epoch
        # sized floating-point timestamps. Keep them strictly positive so
        # replay/search cannot treat a valid fraction as zero-time traversal.
        return 1e-6 if fraction > 0 else 0.0


def check_fifo(
    provider: TravelTimeProvider,
    edge: RoadEdge,
    start: datetime,
    end: datetime,
    step: timedelta,
) -> datetime | None:
    """First sampled entry time where entering later arrives earlier, else ``None``.

    Sampling can miss violations between samples; it is a check, not a proof.
    """
    previous = None
    t = start
    while t <= end:
        arrival = t + timedelta(seconds=provider.traversal_seconds(edge, t))
        if previous is not None and arrival < previous:
            return t
        previous = arrival
        t += step
    return None
