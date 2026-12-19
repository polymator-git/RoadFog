"""Typed data shared by the routing engine. Units: metres, seconds, tonnes."""

from dataclasses import dataclass, field
from datetime import datetime
from types import MappingProxyType
from typing import Mapping, NamedTuple


class Coordinate(NamedTuple):
    lat: float
    lon: float


class EdgeId(NamedTuple):
    """Identity of one directed edge. ``key`` separates parallel roads."""

    u: int
    v: int
    key: int


def _frozen(mapping: Mapping) -> Mapping:
    if isinstance(mapping, MappingProxyType):  # already read-only; share it
        return mapping
    return MappingProxyType(dict(mapping))


@dataclass(frozen=True)
class RoadNode:
    id: int
    lat: float
    lon: float
    tags: Mapping[str, object] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "tags", _frozen(self.tags))


@dataclass(frozen=True)
class RoadEdge:
    id: EdgeId
    length_m: float
    geometry: tuple[Coordinate, ...]  # ordered u -> v
    road_class: str
    way_ids: tuple[int, ...] = ()
    tags: Mapping[str, object] = field(default_factory=dict)  # raw OSM tags

    def __post_init__(self):
        if not 0 < self.length_m < float("inf"):
            raise ValueError(f"edge {self.id}: length must be positive and finite")
        if len(self.geometry) < 2:
            raise ValueError(f"edge {self.id}: geometry needs at least two points")
        object.__setattr__(self, "tags", _frozen(self.tags))


@dataclass(frozen=True)
class TurnRestriction:
    """OSM via-node restriction. ``kind`` is ``"no"`` or ``"only"``."""

    kind: str
    from_way: int
    via_node: int
    to_way: int
    turn: str = ""  # e.g. "no_u_turn"
    except_modes: frozenset[str] = frozenset()
    mode: str | None = None  # set for restriction:<mode> relations


@dataclass(frozen=True)
class VehicleProfile:
    mode: str = "motorcar"  # motorcar | motorcycle | hgv | bus
    height_m: float | None = None
    width_m: float | None = None
    length_m: float | None = None
    weight_t: float | None = None


@dataclass(frozen=True)
class Closure:
    """A closure supplied by the caller. There is no live closure feed.

    ``start``/``end`` are timezone-aware; ``None`` means unbounded.
    """

    edge_ids: frozenset[EdgeId] = frozenset()
    way_ids: frozenset[int] = frozenset()
    node_ids: frozenset[int] = frozenset()
    start: datetime | None = None
    end: datetime | None = None
    reason: str = "closure"

    def __post_init__(self):
        for moment in (self.start, self.end):
            if moment is not None and moment.utcoffset() is None:
                raise ValueError("closure times must be timezone-aware")

    def active_at(self, at: datetime | None) -> bool:
        """With no query time, any closure is conservatively active."""
        if at is None:
            return True
        if at.utcoffset() is None:
            raise ValueError("query time must be timezone-aware")
        if self.start is not None and at < self.start:
            return False
        return self.end is None or at < self.end


@dataclass(frozen=True)
class Verdict:
    allowed: bool
    reasons: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class Snap:
    edge_id: EdgeId
    point: Coordinate
    fraction: float  # position along the edge, 0 at u and 1 at v
    distance_m: float


@dataclass(frozen=True)
class PathResult:
    status: str  # "ok" | "no_route" | "origin_snap_failed" | "destination_snap_failed"
    edges: tuple[EdgeId, ...] = ()
    origin: Snap | None = None
    destination: Snap | None = None
    length_m: float | None = None
    warnings: tuple[str, ...] = ()
