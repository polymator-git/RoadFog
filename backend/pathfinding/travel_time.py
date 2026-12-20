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
from .speed import SightDistanceSpeedModel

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
    sampling grid (Ichoua, Gendreau and Potvin, 2003). Because the search
    carries exact arrival times, a slowdown on one road delays the arrival at
    the next, and so changes the forecast met there.

    ``speed_model`` (``speed.py``) never raises a speed above free flow, so free
    flow stays a valid lower bound for A*. Unknown visibility keeps the
    free-flow speed and is counted in ``unknown_lookups``; its exposure is
    separately reported as unknown.

    ``risk_basis`` says what fog-risk seconds are counted on:

    - ``"distance"`` (default): seconds the stretch takes at free flow, so
      fog risk follows the distance driven in fog and a slowdown costs time
      only. Without it, the extra seconds of a slowdown would be charged
      again as fog risk.
    - ``"time"``: seconds actually driven, as without speed changes.
    """

    source = "visibility_adjusted_free_flow"
    time_invariant = False
    fifo = True

    def __init__(self, base: FreeFlowTravelTime, field, speed_model=None, *,
                 spacing_m: float = 1_000.0, risk_basis: str = "distance"):
        if spacing_m <= 0:
            raise ValueError("spacing_m must be positive")
        if risk_basis not in ("distance", "time"):
            raise ValueError("risk_basis must be distance or time")
        self.base, self.field = base, field
        self.speed_model = speed_model or SightDistanceSpeedModel()
        self.spacing_m = spacing_m
        self.risk_basis = risk_basis
        self.max_speed_mps = base.max_speed_mps
        self.unknown_lookups = 0
        self._roads: dict = {}    # edge id -> (free-flow m/s, ((end fraction, cell), ...))
        self._limits: dict = {}   # (cell, slot) -> speed model limit
        self._unslowed: dict = {}  # edge id -> no loaded slot of any of its cells slows it (one request only)
        self._free_mps: dict = {}  # edge id -> free-flow m/s
        self._floor = None  # see _corridor_floor
        self._cell_least: dict | None = None  # cell -> least visibility loaded (see _least_visibility)

    def speed_kph(self, edge: RoadEdge) -> tuple[float, str]:
        """The free-flow speed the visibility limits apply to, and its basis."""
        return self.base.speed_kph(edge)

    def free_seconds(self, edge: RoadEdge, a: float, b: float) -> float:
        """Seconds from ``a`` to ``b`` at free flow."""
        return (b - a) * edge.length_m / (self.base.speed_kph(edge)[0] / 3.6)

    def risk_seconds(self, edge: RoadEdge, a: float, b: float, seconds: float) -> float | None:
        """Seconds that fog risk is counted on for this stretch; ``None`` means the
        seconds driven (``risk_basis="time"``)."""
        return self.free_seconds(edge, a, b) if self.risk_basis == "distance" else None

    def min_seconds(self, edge: RoadEdge) -> float:
        return edge.length_m / (self.base.speed_kph(edge)[0] / 3.6)

    def limit_of(self, visibility_m: float | None) -> float:
        """The speed model's limit at this visibility; neutral when it is unknown."""
        limit = self.speed_model.limit(visibility_m)
        return self.speed_model.NEUTRAL if limit is None else limit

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

    def limit(self, cell, slot: int) -> float:
        """The speed model's limit in one cell and forecast slot (cached)."""
        key = (cell, slot)
        limit = self._limits.get(key)
        if limit is None:
            limit = self.speed_model.limit(self.field.visibility_in(cell, slot))
            if limit is None:
                self.unknown_lookups += 1
                limit = self.speed_model.NEUTRAL
            self._limits[key] = limit
        return limit

    def slowness(self, cell, slot: int, free_mps: float) -> float:
        """Free-flow speed over the speed driven, in one cell and slot."""
        return free_mps / self.speed_model.speed(free_mps, self.limit(cell, slot))

    def _never_slowed(self, edge: RoadEdge, speed: float, pieces) -> bool:
        """Whether nothing in the forecast loaded for this request slows the road
        anywhere: then it takes free-flow time whenever it is driven. Only once
        the whole forecast is loaded (``PredictionExposureEvaluator.prepare``);
        a cell the load did not reach is never taken for clear."""
        known = self._unslowed.get(edge.id)
        if known is None:
            least = self._least_visibility()
            known = least is not None
            for _, cell in pieces if known else ():
                worst = least.get(cell)
                if worst is None or self.speed_model.speed(speed, self.limit_of(worst)) < speed:
                    known = False
                    break
            self._unslowed[edge.id] = known
        return known

    def _corridor_floor(self):
        """The limit at the least visibility loaded anywhere, at any time; ``None``
        before the forecast is loaded."""
        if self._floor is None:
            stated = getattr(getattr(self.field, "provider", None), "least_visibility_m", None)
            least = self._least_visibility()
            if callable(stated):  # a provider that knows its worst visibility everywhere, always
                self._floor = self.limit_of(stated())
            elif least is not None:
                self._floor = self.limit_of(min(least.values(), default=math.inf))
        return self._floor

    def _least_visibility(self) -> dict | None:
        """Least visibility in each loaded cell at any loaded time (inf if never
        known): the limits are monotonic in visibility, so its limit is the cell's
        least. ``None`` before the forecast is loaded."""
        if self._cell_least is None and getattr(self.field, "loaded", False):
            least: dict = {}
            for (i, j, _), p in list(self.field._cache.items()):
                known = (p.visibility_m if p is not None and p.status == "ok" and p.visibility_m is not None
                         else math.inf)
                cell = (i, j)
                if known < least.get(cell, math.inf) or cell not in least:
                    least[cell] = known
            self._cell_least = least
        return self._cell_least

    def seconds_between(self, edge: RoadEdge, entry_time: datetime, a: float, b: float) -> float:
        if not 0 <= a <= b <= 1:
            raise ValueError("need 0 <= a <= b <= 1")
        free = self._free_mps.get(edge.id)
        if free is None:
            free = self._free_mps[edge.id] = self.base.speed_kph(edge)[0] / 3.6
        floor = self._corridor_floor()
        if floor is not None and self.speed_model.speed(free, floor) >= free:
            return (b - a) * edge.length_m / free  # the corridor's worst visibility does not slow it
        speed, pieces = self._road(edge)
        if self._never_slowed(edge, speed, pieces):
            return (b - a) * edge.length_m / speed
        slot_s = self.field.slot_s
        entered = (entry_time - EPOCH).total_seconds()
        slot = math.floor(entered / slot_s)
        elapsed, position = 0.0, a
        apply = self.speed_model.speed
        for end, cell in pieces:
            if end <= position:
                continue
            stop = min(end, b)
            metres = (stop - position) * edge.length_m
            while True:
                v = apply(speed, self.limit(cell, slot))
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


class SpeedHook:
    """``(base, exposure) -> VisibilityTravelTime``: what an exposure model
    registers so that its forecast also sets speeds (``api.register_exposure_model``)."""

    def __init__(self, speed_model, risk_basis: str = "distance"):
        self.speed_model, self.risk_basis = speed_model, risk_basis

    def __call__(self, base, exposure):
        return VisibilityTravelTime(base, exposure, self.speed_model, risk_basis=self.risk_basis)

    def describe(self) -> dict:
        return {**self.speed_model.describe(), "fog_risk_basis": self.risk_basis}


def speed_hook_from_env() -> SpeedHook | None:
    """The hook ``FOGROUTE_VISIBILITY_SPEEDS`` and ``FOGROUTE_FOG_RISK_BASIS``
    ask for; ``None`` for free-flow speeds in fog."""
    from .speed import risk_basis_from_env, speed_model_from_env
    model = speed_model_from_env()
    return None if model is None else SpeedHook(model, risk_basis_from_env())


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
