"""Algorithm abstraction and registry for route search."""

from __future__ import annotations

from typing import Protocol

from .costs import ObjectiveWeights, ReferenceScales
from .search.time_dependent import TimeDependentRoute, search_route


class RoutingAlgorithm(Protocol):
    name: str

    def search(self, context, weights: ObjectiveWeights, scales: ReferenceScales, **options) -> TimeDependentRoute:
        ...


class TimeDependentAStar:
    name = "time_dependent_astar"

    def search(self, context, weights, scales, **options):
        return search_route(context, weights, scales, **options)


class AlgorithmRegistry:
    def __init__(self):
        self._algorithms = {"time_dependent_astar": TimeDependentAStar()}
        self._aliases = {"astar": "time_dependent_astar", "time_dependent": "time_dependent_astar"}

    @property
    def supported(self) -> tuple[str, ...]:
        return tuple(sorted(self._algorithms))

    def resolve(self, name: str | None) -> RoutingAlgorithm:
        canonical = self._aliases.get(name, name) if name else "time_dependent_astar"
        try:
            return self._algorithms[canonical]
        except KeyError as error:
            raise ValueError(f"unsupported routing algorithm {name!r}; supported: {sorted(self._algorithms)}") from error


ALGORITHM_REGISTRY = AlgorithmRegistry()
