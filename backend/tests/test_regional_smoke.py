"""Smoke test against a built regional store (run with ``-m regional``).

Build it first: ``python -m pathfinding.ingest india-northern`` (or ``india``).
Cases outside the built regions are skipped.
"""

import time
from datetime import datetime, timezone

import pytest

from pathfinding.corridor import CoverageError
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure
from pathfinding.optimizer import RouteRequest, RoutingEngine
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate
from pathfinding.travel_time import FreeFlowTravelTime

# Places, and the kilometres a sensible route between them has. Nothing in the engine depends on these.
CASES = {
    "delhi-chandigarh": (Coordinate(28.6139, 77.2090), Coordinate(30.7333, 76.7794), (230, 300)),
    "delhi-local": (Coordinate(28.7041, 77.1025), Coordinate(28.7150, 77.1150), (1, 6)),
    "delhi-ludhiana": (Coordinate(28.6139, 77.2090), Coordinate(30.9010, 75.8573), (290, 360)),
    "bikaner-amritsar": (Coordinate(28.0229, 73.3119), Coordinate(31.6340, 74.8723), (430, 560)),
    "bengaluru-mysuru": (Coordinate(12.9766, 77.5993), Coordinate(12.3052, 76.6552), (130, 175)),
    "mumbai-pune": (Coordinate(18.9438, 72.8353), Coordinate(18.5286, 73.8746), (135, 180)),
    "delhi-bengaluru": (Coordinate(28.6315, 77.2167), Coordinate(12.9766, 77.5993), (1950, 2500)),
}


@pytest.mark.regional
@pytest.mark.parametrize("case", sorted(CASES))
def test_regional_route(case):
    registry = RegionRegistry(load_regions())
    if not registry.available():
        pytest.skip("no regional store built")
    origin, destination, (least, most) = CASES[case]
    started = time.monotonic()
    try:
        provider = registry.select(origin, destination)
    except CoverageError:
        pytest.skip("not in a built region")
    engine = RoutingEngine(lambda a, b: provider)
    depart = datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc)
    plan = engine.plan(RouteRequest(origin, destination, depart, max_routes=3), ClearExposure())
    assert plan.status == "ok" and plan.routes
    for route in plan.routes:  # replayed from scratch: one-ways, restrictions, barriers, vehicle limits
        result = evaluate_route(plan.graph, route.candidate.path, depart, FreeFlowTravelTime(), ClearExposure(),
                                policy=FeasibilityPolicy())
        assert result.valid, result.problems
    fastest = min(plan.routes, key=lambda r: r.candidate.evaluation.metrics.drive_s)
    assert least <= fastest.candidate.path.length_m / 1000 <= most
    assert fastest.candidate.path.origin.distance_m <= 1000 and fastest.candidate.path.destination.distance_m <= 1000
    print(f"\n{case}: region={provider.region} edges={len(plan.graph.edges)} routes={len(plan.routes)}"
          f" km={fastest.candidate.path.length_m / 1000:.1f} drive_min={fastest.candidate.evaluation.metrics.drive_s / 60:.0f}"
          f" seconds={time.monotonic() - started:.1f}")


@pytest.mark.regional
def test_an_island_and_the_mainland_have_no_road_connection():
    registry = RegionRegistry(load_regions())
    mainland, island = Coordinate(28.6315, 77.2167), Coordinate(11.6683, 92.7378)
    try:
        provider = registry.select(mainland, island)
    except CoverageError:
        pytest.skip("not in a built region")
    engine = RoutingEngine(lambda a, b: provider)
    started = time.monotonic()
    plan = engine.plan(RouteRequest(mainland, island, datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc)), ClearExposure())
    assert plan.status == "no_road_connection" and not plan.routes
    assert time.monotonic() - started < 30
