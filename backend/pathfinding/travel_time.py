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
