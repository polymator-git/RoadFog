"""Search-space selection between an origin and a destination.

A corridor is a deliberate restriction of the road network: important roads
inside a buffer around the straight origin-destination line, plus every road
near each end. On a long trip only the main roads matter far from both ends
(``fade``): a driver does not cross a country on local roads, and a corridor of
all of them would not fit in memory. Routes outside it cannot be found; expansion widens it when no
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
    """No configured dataset covers the requested points.

    ``code`` is ``outside_india`` when a point is not in India at all, else
    ``outside_coverage``. ``points`` says, per role (``origin``,
    ``destination``), whether that point is in India and on a built road map.
    """

    def __init__(self, message: str, *, code: str = "outside_coverage",
                 points: dict[str, dict] | None = None, regions: list[str] | None = None):
        super().__init__(message)
        self.code = code
        self.points = points or {}
        self.regions = regions or []


@dataclass(frozen=True)
class CorridorSpec:
    buffer_ratio: float = 0.15        # buffer width as a share of crow-fly distance
    min_buffer_m: float = 5_000.0
    max_rank: int = ROAD_RANKS["tertiary"]  # road ranks kept along the corridor
    endpoint_radius_m: float = 5_000.0      # all roads within this of each end
    # (rank, metres): roads of this rank or lesser ones only within this of an end
    fade: tuple[tuple[int, float], ...] = ((ROAD_RANKS["tertiary"], 150_000.0),
                                           (ROAD_RANKS["secondary"], 400_000.0))

    def buffer_m(self, distance_m: float) -> float:
        return max(self.min_buffer_m, self.buffer_ratio * distance_m)

    def as_dict(self) -> dict:
        return asdict(self)


DEFAULT_EXPANSION = (
    CorridorSpec(),
    CorridorSpec(0.3, 10_000.0, ROAD_RANKS["tertiary"], 15_000.0),
    CorridorSpec(0.3, 10_000.0, ROAD_RANKS["unclassified"], 30_000.0),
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
