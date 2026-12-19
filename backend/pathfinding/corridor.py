"""Search-space selection between an origin and a destination.

A corridor is a deliberate restriction of the road network: important roads
inside a buffer around the straight origin-destination line, plus every road
near each end. Routes outside it cannot be found; expansion widens it when no
route exists. Nothing here depends on a particular geography.
"""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Protocol, Sequence

from .feasibility import FeasibilityPolicy
from .geo import haversine_m
from .graph import RoadGraph
from .osm import ROAD_RANKS
from .schemas import Coordinate, PathResult
from .traversal import find_feasible_path


class GraphTooLargeError(ValueError):
    pass


class CoverageError(ValueError):
    """No configured dataset covers the requested points."""


@dataclass(frozen=True)
class CorridorSpec:
    buffer_ratio: float = 0.15        # buffer width as a share of crow-fly distance
    min_buffer_m: float = 5_000.0
    max_rank: int = ROAD_RANKS["tertiary"]  # road ranks kept along the corridor
    endpoint_radius_m: float = 5_000.0      # all roads within this of each end

    def buffer_m(self, distance_m: float) -> float:
        return max(self.min_buffer_m, self.buffer_ratio * distance_m)

    def as_dict(self) -> dict:
        return asdict(self)


DEFAULT_EXPANSION = (
    # Long intercity requests otherwise make the first corridor tens of
    # kilometres wide (15% of the trip), overwhelming a regional store.
    # Start with a highway/tertiary corridor and widen only when connectivity
    # proves it necessary.
    CorridorSpec(0.05, 5_000.0, ROAD_RANKS["tertiary"], 5_000.0),
    CorridorSpec(0.10, 8_000.0, ROAD_RANKS["tertiary"], 15_000.0),
    CorridorSpec(0.20, 10_000.0, ROAD_RANKS["unclassified"], 30_000.0),
)


class GraphProvider(Protocol):
    def corridor(self, origin: Coordinate, destination: Coordinate, spec: CorridorSpec) -> RoadGraph:
        """Raise ``GraphTooLargeError`` or ``CoverageError`` when it cannot serve."""
        ...


def route_with_expansion(
    provider: GraphProvider,
    origin: Coordinate,
    destination: Coordinate,
    policy: FeasibilityPolicy,
    *,
    specs: Sequence[CorridorSpec] = DEFAULT_EXPANSION,
    at: datetime | None = None,
    max_snap_m: float = 250.0,
) -> tuple[RoadGraph, PathResult]:
    """Try each corridor in turn until a feasible connection exists.

    Raises ``GraphTooLargeError`` if even the first corridor is too large;
    a later corridor that is too large ends the expansion.
    """
    graph = result = None
    distance = haversine_m(origin, destination)
    for spec in specs:
        if spec.buffer_m(distance) < 0 or spec.endpoint_radius_m < max_snap_m:
            raise ValueError("corridor must cover the snapping radius")
        try:
            graph = provider.corridor(origin, destination, spec)
        except GraphTooLargeError:
            if graph is None:
                raise
            break
        result = find_feasible_path(graph, policy, origin, destination, at=at, max_snap_m=max_snap_m)
        if result.status == "ok":
            break
    return graph, result
