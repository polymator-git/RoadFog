"""Smoke test against a built regional store (run with ``-m regional``).

Build it first: ``python -m pathfinding.ingest india-northern``.
"""

import time
from datetime import datetime, timezone

import pytest

from pathfinding.corridor import route_with_expansion
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate
from pathfinding.travel_time import FreeFlowTravelTime

# Demonstration corridor only; nothing in the engine depends on it.
CASES = {
    "delhi-chandigarh": (Coordinate(28.6139, 77.2090), Coordinate(30.7333, 76.7794)),
    "delhi-local": (Coordinate(28.7041, 77.1025), Coordinate(28.7150, 77.1150)),
}


@pytest.mark.regional
@pytest.mark.parametrize("case", sorted(CASES))
def test_regional_route(case):
    registry = RegionRegistry(load_regions())
    if not registry.available():
        pytest.skip("no regional store built")
    origin, destination = CASES[case]
    started = time.monotonic()
    provider = registry.select(origin, destination)
    policy = FeasibilityPolicy()
    graph, path = route_with_expansion(provider, origin, destination, policy)
    loaded = time.monotonic() - started
    assert path.status == "ok", path
    result = evaluate_route(
        graph, path, datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc),
        FreeFlowTravelTime(), ClearExposure(), policy=policy,
    )
    assert result.valid, result.problems
    print(f"\n{case}: region={provider.region} nodes={len(graph.nodes)} edges={len(graph.edges)}"
          f" corridor={graph.metadata['corridor']} path_edges={len(path.edges)}"
          f" km={path.length_m / 1000:.1f} drive_min={result.metrics.drive_s / 60:.0f}"
          f" seconds={loaded:.1f}")
