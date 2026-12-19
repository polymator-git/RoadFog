"""GET /api/predict-station: the trained station nowcast, kept apart from routing."""

import csv
import sys
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import main

pytest.importorskip("xgboost")
pytest.importorskip("pandas")

LATEST = datetime(2026, 12, 19, 3, tzinfo=timezone.utc)
COLUMNS = ["station", "valid", "lat", "lon", "vsby", "tmpf", "dwpf", "relh", "sknt", "drct", "p01i"]


@pytest.fixture
def station(tmp_path, monkeypatch):
    """A METAR file with one good station (VIDP) and one whose reports have gaps (VIXX)."""
    path = tmp_path / "metar.csv"
    with open(path, "w", newline="") as handle:
        out = csv.writer(handle)
        out.writerow(COLUMNS)
        for name, minutes in (("VIDP", 30), ("VIXX", 240)):
            for k in range(14):
                when = LATEST - timedelta(minutes=minutes * k)
                out.writerow([name, when.strftime("%Y-%m-%d %H:%M"), 28.5667, 77.1167, 0.5, 48, 47, 96, 2, 90, 0])
    monkeypatch.setenv("FOGROUTE_METAR_CSV", str(path))
    return TestClient(main.app)


def test_prediction_is_labelled_as_an_uncalibrated_station_nowcast(station):
    answer = station.get("/api/predict-station/vidp")
    assert answer.status_code == 200, answer.text
    data = answer.json()
    assert data["station"] == "VIDP" and data["prediction_horizon_minutes"] == 30
    assert 0 <= data["low_visibility_probability"] <= 1
    assert data["probability_calibrated"] is False
    assert data["scope"] == "station" and data["used_for_routing"] is False
    assert data["latest_observation"].startswith("2026-12-19 03:00")


def test_a_station_without_six_hours_of_reports_is_refused(station):
    assert station.get("/api/predict-station/VIXX").status_code == 422
    assert station.get("/api/predict-station/NONE").status_code == 422


def test_missing_observations_are_unavailable_not_guessed(monkeypatch, tmp_path):
    monkeypatch.setenv("FOGROUTE_METAR_CSV", str(tmp_path / "absent.csv"))
    answer = TestClient(main.app).get("/api/predict-station/VIDP")
    assert answer.status_code == 503 and str(tmp_path) not in answer.text


def test_without_the_optional_packages_the_endpoint_says_so(monkeypatch):
    monkeypatch.setitem(sys.modules, "models.fog_predictor", None)  # what a failed import looks like
    answer = TestClient(main.app).get("/api/predict-station/VIDP")
    assert answer.status_code == 503 and "requirements-station.txt" in answer.text


def test_the_station_model_is_not_a_routing_model():
    from pathfinding import api
    assert not any("xgb" in name or "station" in name for name in api.EXPOSURE_MODELS)
