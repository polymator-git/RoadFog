"""Edge traversal durations (seconds). Clock time lives in ``evaluation``.

The default provider gives free-flow estimates from OSM speed limits or
per-class defaults. It has no traffic data, so its ETAs are estimates.
"""

import math
import re
from datetime import datetime, timedelta, timezone
from typing import Mapping, Protocol

from .geo import edge_profile, point_at
from .osm import base_class
from .schemas import RoadEdge
from .speed import VisibilitySpeedModel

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
    """Optional members, read with ``getattr``:

    ``time_invariant`` (bool)
        durations never depend on the entry time;
    ``fifo`` (bool)
        entering later never means arriving earlier (needed for a
        one-label-per-road fastest-route search);
    ``min_seconds(edge)``
        a duration no entry time can beat (a tighter bound than ``max_speed_mps``);
    ``seconds_between(edge, entry_time, a, b)``
        like ``traversal_seconds`` for the part between two length fractions,
        for providers whose speed varies along one edge.
    """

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

    def settings(self) -> tuple:
        """Everything the speeds depend on besides the road."""
        return (tuple(sorted(self.speeds_kph.items())), self.maxspeed_factor, self.min_kph, self.max_kph)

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


def seconds_between(provider: TravelTimeProvider, edge: RoadEdge, entry_time: datetime,
                    a: float, b: float) -> float:
    """Seconds to drive ``edge`` from fraction ``a`` to ``b``, entering at ``entry_time``."""
    between = getattr(provider, "seconds_between", None)
    return provider.traversal_seconds(edge, entry_time, b - a) if between is None else between(edge, entry_time, a, b)


EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


class VisibilityTravelTime:
    """Free-flow speeds reduced where low visibility is forecast.

    ``field`` is the request's ``PredictionExposureEvaluator``, so speeds and
    exposure come from the same forecast on the same lattice. Its visibility is
    constant within one cell and one time slot, which makes the speed at a
    given place piecewise constant in time. A traversal is integrated through
    those pieces: when a slot ends on the way, the rest of the road is driven
    at the next slot's speed. Two vehicles following the same speed field
    cannot overtake each other, so this is FIFO by construction, with no
    sampling grid (Ichoua, Gendreau and Potvin, 2003).

    Factors never exceed 1, so free flow stays a valid lower bound for A*.
    Unknown visibility keeps the free-flow speed and is counted in
    ``unknown_lookups``; its exposure is separately reported as unknown. The
    factors are uncalibrated estimates, not legal or safe speeds.
    """

    source = "visibility_adjusted_free_flow"
    time_invariant = False
    fifo = True

    def __init__(self, base: FreeFlowTravelTime, field, speed_model: VisibilitySpeedModel | None = None, *,
                 spacing_m: float = 1_000.0):
        if spacing_m <= 0:
            raise ValueError("spacing_m must be positive")
        self.base, self.field = base, field
        self.speed_model = speed_model or VisibilitySpeedModel()
        self.spacing_m = spacing_m
        self.max_speed_mps = base.max_speed_mps
        self.slowest_factor = min(1.0, *(f for _, f in self.speed_model.thresholds))
        self.unknown_lookups = 0
        self._roads: dict = {}    # edge id -> (free-flow m/s, ((end fraction, cell), ...))
        self._factors: dict = {}  # (cell, slot) -> speed factor

    def speed_kph(self, edge: RoadEdge) -> tuple[float, str]:
        """The free-flow speed the visibility factors apply to, and its basis."""
        return self.base.speed_kph(edge)

    def min_seconds(self, edge: RoadEdge) -> float:
        return edge.length_m / (self.base.speed_kph(edge)[0] / 3.6)

    def fastest_factor(self, visibility_m: float | None) -> float:
        """Speed factor at this visibility; 1 when it is unknown."""
        factor = self.speed_model.factor(visibility_m)
        return 1.0 if factor is None else factor

    def share(self, graph) -> None:
        """Keep what is known about each road with the graph, for later requests."""
        if type(self.base) is FreeFlowTravelTime and getattr(self.field, "touched_in", None) is graph:
            self._roads = graph.keep("visibility_roads", (self.base.settings(), self.field.cell_deg, self.spacing_m),
                                     dict)

    def _road(self, edge: RoadEdge):
        road = self._roads.get(edge.id)
        if road is None:
            only = getattr(self.field, "only_cell", lambda _: None)(edge)
            if only is not None:
                road = self._roads[edge.id] = (self.base.speed_kph(edge)[0] / 3.6, ((1.0, only),))
                return road
            count = max(1, math.ceil(edge.length_m / self.spacing_m))
            profile = edge_profile(edge.geometry)
            pieces: list = []
            for k in range(count):
                cell = self.field.cell_of(point_at(edge.geometry, profile, (k + 0.5) / count))
                if pieces and pieces[-1][1] == cell:
                    pieces[-1] = ((k + 1) / count, cell)
                else:
                    pieces.append(((k + 1) / count, cell))
            road = self._roads[edge.id] = (self.base.speed_kph(edge)[0] / 3.6, tuple(pieces))
        return road

    def _factor(self, cell, slot: int) -> float:
        key = (cell, slot)
        factor = self._factors.get(key)
        if factor is None:
            factor = self.speed_model.factor(self.field.visibility_in(cell, slot))
            if factor is None:
                self.unknown_lookups += 1
                factor = 1.0
            self._factors[key] = factor
        return factor

    def seconds_between(self, edge: RoadEdge, entry_time: datetime, a: float, b: float) -> float:
        if not 0 <= a <= b <= 1:
            raise ValueError("need 0 <= a <= b <= 1")
        speed, pieces = self._road(edge)
        slot_s = self.field.slot_s
        entered = (entry_time - EPOCH).total_seconds()
        slot = math.floor(entered / slot_s)
        elapsed, position = 0.0, a
        for end, cell in pieces:
            if end <= position:
                continue
            stop = min(end, b)
            metres = (stop - position) * edge.length_m
            while True:
                v = speed * self._factor(cell, slot)
                left_in_slot = (slot + 1) * slot_s - (entered + elapsed)
                if metres <= v * left_in_slot:
                    elapsed += metres / v
                    break
                if left_in_slot > 0:
                    elapsed += left_in_slot
                    metres -= v * left_in_slot
                slot += 1
            position = stop
            if position >= b:
                break
        return elapsed

    def traversal_seconds(self, edge: RoadEdge, entry_time: datetime, fraction: float = 1.0) -> float:
        return self.seconds_between(edge, entry_time, 0.0, fraction)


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
