"""Validates data_pipeline/station_inventory.py's actual output against the
real file fetched from the Iowa Environmental Mesonet (Phase 2, step 2 of
.claude/plans/dreamy-foraging-key.md -- one approved, bounded metadata
request, made once, no historical METAR data).

This is REAL DATA validation, not a synthetic fixture test: it reads the
actual data/raw/north_india_stations.csv this session downloaded. It is
skipped (not faked) if that file is absent -- e.g. a fresh checkout that
hasn't run data_pipeline/station_inventory.py -- so CI/offline runs never
need network access and never see a fabricated substitute standing in for
real data.
"""
from pathlib import Path

import pandas as pd
import pytest

from pathfinding.station_model import load_station_roster

ROSTER_PATH = Path(__file__).resolve().parents[1] / "data" / "raw" / "north_india_stations.csv"

pytestmark = pytest.mark.skipif(not ROSTER_PATH.exists(),
                                reason="data/raw/north_india_stations.csv not present; run "
                                       "data_pipeline/station_inventory.py (one approved network call) first")


def test_roster_file_has_the_expected_station_inventory_columns():
    frame = pd.read_csv(ROSTER_PATH)
    assert {"stid", "station_name", "lat", "lon", "elev", "begints", "endts", "iem_network"} <= set(frame.columns)
    assert (frame["iem_network"] == "IN__ASOS").all()  # the filter in station_inventory.py was applied correctly


def test_roster_is_restricted_to_the_declared_north_india_bounding_box():
    frame = pd.read_csv(ROSTER_PATH)
    assert (frame["lat"].between(23.0, 35.5)).all()
    assert (frame["lon"].between(69.0, 89.5)).all()


def test_roster_has_no_duplicate_station_ids():
    frame = pd.read_csv(ROSTER_PATH)
    assert frame["stid"].is_unique


def test_load_station_roster_reads_the_real_file_without_error():
    roster = load_station_roster(ROSTER_PATH)
    assert len(roster) > 0
    assert all(23.0 <= s.position.lat <= 35.5 for s in roster)
    assert all(69.0 <= s.position.lon <= 89.5 for s in roster)
    ids = [s.station_id for s in roster]
    assert len(ids) == len(set(ids))


def test_real_roster_size_and_density_are_reported_not_assumed():
    """No pass/fail threshold here -- this test exists to make the real
    station count and density visible in test output (run with -s), since
    IDW interpolation quality depends on it and it must not be assumed."""
    from pathfinding.station_model import haversine_km
    roster = load_station_roster(ROSTER_PATH)
    nearest_km = []
    for s in roster:
        ds = sorted(haversine_km(s.position, o.position) for o in roster if o is not s)
        if ds:
            nearest_km.append(ds[0])
    nearest_km.sort()
    print(f"\nreal North India station count: {len(roster)}")
    if nearest_km:
        print(f"nearest-neighbour spacing (km): min={nearest_km[0]:.1f} "
              f"median={nearest_km[len(nearest_km) // 2]:.1f} max={nearest_km[-1]:.1f}")
