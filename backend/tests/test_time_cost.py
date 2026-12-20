"""P2: travel time, timestamps, mock exposure and objectives."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from conftest import coordinate, make_edge, midpoint
from pathfinding.costs import DetourBounds, ObjectiveWeights, ReferenceScales, RouteMetrics, objective
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure, ExposureEstimate, FogPrediction, FogZone, SyntheticFogExposure
from pathfinding.schemas import Closure
from pathfinding.travel_time import FreeFlowTravelTime, check_fifo, parse_maxspeed
from pathfinding.traversal import find_feasible_path

UTC = timezone.utc
DEPART = datetime(2026, 12, 20, 0, 30, tzinfo=UTC)
FREE = FreeFlowTravelTime()
CAR = FeasibilityPolicy()


def path(town):
    result = find_feasible_path(town, CAR, midpoint(1, 4), midpoint(5, 6))
    assert result.status == "ok"
    return result


def run(town, exposure=ClearExposure(), departure=DEPART, travel=FREE, **kwargs):
    return evaluate_route(town, path(town), departure, travel, exposure, **kwargs)


# --- travel time ---

@pytest.mark.parametrize("raw, kph", [
    ("60", 60), ("60 km/h", 60), ("30 mph", 48.28), ("50;80", 50),
    ("IN:urban", None), ("none", None), ("walk", None), (None, None), ("0", None),
])
def test_parse_maxspeed(raw, kph):
    assert parse_maxspeed(raw) == (pytest.approx(kph, abs=0.01) if kph else None)


def test_speed_sources_and_units():
    edge = make_edge(1, 2, 12, tags={"maxspeed": "60"})
    speed, basis = FREE.speed_kph(edge)
    assert (speed, basis) == (pytest.approx(51.0), "maxspeed")
    assert FREE.traversal_seconds(edge, DEPART) == pytest.approx(edge.length_m / (51 / 3.6))
    assert FREE.traversal_seconds(edge, DEPART, 0.5) == pytest.approx(edge.length_m / (51 / 3.6) / 2)
    missing = make_edge(1, 2, 12)
    assert FREE.speed_kph(missing) == (20.0, "class_default")
    link = make_edge(1, 2, 12, road_class="primary_link")
    assert FREE.speed_kph(link)[0] == pytest.approx(35.0)
    assert FreeFlowTravelTime({"residential": 30}).speed_kph(missing)[0] == 30
    fast = make_edge(1, 2, 12, tags={"maxspeed": "300"})
    assert FREE.speed_kph(fast)[0] == 120  # clamped
    with pytest.raises(ValueError):
        FreeFlowTravelTime({"residential": 0})


class StepChange:
    """Duration changes at ``switch``; a later entry can arrive earlier if it speeds up."""

    source = "test"
    max_speed_mps = 50.0

    def __init__(self, switch, before_s, after_s):
        self.switch, self.before, self.after = switch, before_s, after_s

    def traversal_seconds(self, edge, entry_time, fraction=1.0):
        return fraction * (self.before if entry_time < self.switch else self.after)


def test_fifo_check():
    edge = make_edge(1, 2, 12)
    switch = DEPART + timedelta(minutes=10)
    end, step = DEPART + timedelta(minutes=20), timedelta(seconds=30)
    assert check_fifo(StepChange(switch, 60, 600), edge, DEPART, end, step) is None
    assert check_fifo(StepChange(switch, 600, 60), edge, DEPART, end, step) == switch
    assert check_fifo(FREE, edge, DEPART, end, step) is None


# --- timestamps ---

def test_timestamps_propagate_and_partial_edges(town):
    result = run(town)
    t = result.traversals
    assert len(t) == 3
    assert t[0].entry_time == DEPART
    assert all(a.exit_time == b.entry_time for a, b in zip(t, t[1:]))
    assert result.arrival == t[-1].exit_time
    total = sum(x.duration_s for x in t)
    assert result.metrics.drive_s == pytest.approx(total)
    assert (result.arrival - DEPART).total_seconds() == pytest.approx(total, abs=1e-5)
    assert (t[0].start_fraction, t[-1].end_fraction) == (pytest.approx(0.5, abs=1e-3), pytest.approx(0.5, abs=1e-3))
    full = town.edges[t[1].edge_id].length_m
    assert t[1].duration_s == pytest.approx(full / (20 / 3.6))
    assert result.metrics.length_m == pytest.approx(path(town).length_m)
    assert any("default class speeds" in w for w in result.warnings)


def test_timezones(town):
    ist = DEPART.astimezone(ZoneInfo("Asia/Kolkata"))
    utc, local = run(town), run(town, departure=ist)
    assert local.departure == utc.departure and local.departure.tzinfo == UTC
    assert local.arrival == utc.arrival
    with pytest.raises(ValueError, match="timezone-aware"):
        run(town, departure=DEPART.replace(tzinfo=None))


def test_time_dependent_durations_use_entry_time(town):
    first = run(town).traversals
    switch = first[1].entry_time + timedelta(seconds=1)
    result = run(town, travel=StepChange(switch, 100, 200))
    assert [t.duration_s for t in result.traversals] == pytest.approx([50, 100, 100])
    later = run(town, travel=StepChange(switch, 100, 200), departure=switch)
    assert [t.duration_s for t in later.traversals] == pytest.approx([100, 200, 100])


def test_timed_closure_checked_at_entry_time(town):
    clear = run(town)
    enter_last = clear.traversals[-1].entry_time
    closure = Closure(way_ids=frozenset({56}), start=enter_last - timedelta(seconds=1))
    policy = FeasibilityPolicy(closures=[closure])
    assert policy.check_edge(town.edges[clear.traversals[-1].edge_id], DEPART).allowed
    assert run(town, policy=policy).problems
    assert run(town, policy=CAR).problems == ()


# --- exposure ---

def test_clear_is_zero_and_ok(town):
    metrics = run(town).metrics
    assert (metrics.exposure, metrics.exposure_status) == (0.0, "ok")


def test_fog_everywhere_accumulates_drive_time(town):
    zone = FogZone(coordinate(2), radius_m=10_000)
    metrics = run(town, SyntheticFogExposure([zone])).metrics
    assert metrics.exposure == pytest.approx(metrics.drive_s)


def test_fog_time_window_depends_on_departure(town):
    drive = run(town).metrics.drive_s
    window = (DEPART + timedelta(hours=1), DEPART + timedelta(hours=3))
    zone = FogZone(coordinate(2), 10_000, start=window[0], end=window[1])
    fog = SyntheticFogExposure([zone])
    assert run(town, fog).metrics.exposure == 0
    inside = run(town, fog, departure=window[0]).metrics.exposure
    assert inside == pytest.approx(drive)
    straddle = run(town, fog, departure=window[0] - timedelta(seconds=drive / 2)).metrics.exposure
    assert 0.3 * drive < straddle < 0.7 * drive


def test_local_fog_only_on_part_of_route(town):
    zone = FogZone(midpoint(5, 6), radius_m=300)
    metrics = run(town, SyntheticFogExposure([zone])).metrics
    assert 0 < metrics.exposure < 0.5 * metrics.drive_s


def test_missing_forecast_is_unknown_not_zero(town):
    gap = SyntheticFogExposure(gaps=[(coordinate(5), 200)])
    metrics = run(town, gap).metrics
    assert (metrics.exposure, metrics.exposure_status) == (None, "unavailable")
    horizon = ClearExposure(horizon=(DEPART, DEPART + timedelta(minutes=1)))
    result = run(town, horizon)
    assert result.metrics.exposure_status == "outside_horizon"
    assert any("exposure unknown" in w for w in result.warnings)


def test_contract_validation():
    with pytest.raises(ValueError):
        ExposureEstimate(None, "ok", "u", "s")
    with pytest.raises(ValueError):
        ExposureEstimate(1.0, "unavailable", "u", "s")
    with pytest.raises(ValueError):
        ExposureEstimate(-1.0, "ok", "u", "s")
    with pytest.raises(ValueError):
        FogPrediction(DEPART, "s", probability=1.5)
    with pytest.raises(ValueError):
        FogPrediction(DEPART.replace(tzinfo=None), "s")


# --- objective ---

BASE = RouteMetrics(drive_s=1000, length_m=20_000, exposure=50.0, exposure_status="ok")


def test_objective_components():
    scales = ReferenceScales.from_baseline(BASE, exposure=100.0)
    weights = ObjectiveWeights(time=1, distance=0.5, exposure=2)
    other = RouteMetrics(1200, 25_000, 10.0, "ok", wait_s=300)
    result = objective(other, weights, scales)
    assert result.time == pytest.approx(1.5)  # waiting counts
    assert result.distance == pytest.approx(0.625)
    assert result.exposure == pytest.approx(0.2)
    assert result.value == pytest.approx(2.325) and result.rankable
    assert objective(BASE, ObjectiveWeights(), scales).value == pytest.approx(1.0)


def test_unknown_exposure_ranking():
    unknown = RouteMetrics(1000, 20_000, None, "unavailable")
    scales = ReferenceScales(1000, 20_000, 1)
    assert not objective(unknown, ObjectiveWeights(exposure=1), scales).rankable
    unweighted = objective(unknown, ObjectiveWeights(), scales)
    assert unweighted.rankable and unweighted.value == 1.0 and "not weighted" in unweighted.reason


@pytest.mark.parametrize("bad", [
    lambda: ObjectiveWeights(time=-1),
    lambda: ObjectiveWeights(0, 0, 0),
    lambda: ObjectiveWeights(time=float("nan")),
    lambda: ReferenceScales(0, 1, 1),
    lambda: ReferenceScales(1, 1, float("inf")),
    lambda: RouteMetrics(-1, 1, 0, "ok"),
])
def test_invalid_weights_and_scales(bad):
    with pytest.raises(ValueError):
        bad()


def test_detour_bounds():
    bounds = DetourBounds(max_extra_s=600, max_extra_ratio=0.25)
    assert bounds.limit_s(BASE) == 1250
    assert bounds.violations(RouteMetrics(1200, 1, 0, "ok"), BASE) == []
    assert len(bounds.violations(RouteMetrics(1700, 1, 0, "ok"), BASE)) == 2
    assert DetourBounds(max_extra_s=600).limit_s(BASE) == 1600
