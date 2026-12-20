"""GET /api/predict-station: the trained station nowcast, directly.

Routing now also consumes this model, spatially generalised and composed with
an Open-Meteo fallback -- see pathfinding/station_model.py and
test_station_model_provider.py -- but this endpoint's own contract (a single
station, a 30-minute horizon, an explicitly uncalibrated probability) is
unchanged and still tested here on its own."""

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


def test_prediction_reports_its_own_calibration_and_threshold_honestly(station):
    """probability_calibrated and the decision threshold must reflect whatever
    calibration/threshold artifacts actually exist on disk (see
    models/trained/xgboost_30m_calibration.json / _decision_threshold.json) --
    never hardcoded, and never claimed unconditionally in either direction."""
    from models.fog_predictor import CALIBRATION_PATH, THRESHOLD_PATH
    import json as _json

    answer = station.get("/api/predict-station/vidp")
    assert answer.status_code == 200, answer.text
    data = answer.json()
    assert data["station"] == "VIDP" and data["prediction_horizon_minutes"] == 30
    assert 0 <= data["low_visibility_probability"] <= 1
    assert data["probability_calibrated"] is CALIBRATION_PATH.exists()
    if THRESHOLD_PATH.exists():
        assert data["decision_threshold"] == _json.loads(THRESHOLD_PATH.read_text())["threshold"]
    else:
        assert data["decision_threshold"] == 0.5
    assert data["scope"] == "station"
    assert data["used_for_routing"] is True  # via pathfinding.station_model.StationModelPredictionProvider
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


def test_the_station_model_is_wired_into_routing_via_a_fallback_composite():
    """As of this session's integration (see .claude/plans/dreamy-foraging-key.md),
    'station_model' IS a selectable exposure model -- but it must never present
    itself as a replacement for Open-Meteo's spatial/temporal coverage: it has
    to be a composite that defers to Open-Meteo for anything it cannot itself
    answer (no nearby station, or beyond its 30-minute horizon), and it must
    not claim to be synthetic or calibrated."""
    from pathfinding import api
    assert "station_model" in api.EXPOSURE_MODELS
    factory, synthetic = api.EXPOSURE_MODELS["station_model"]
    assert synthetic is False
    evaluator = factory(None, datetime.now(timezone.utc))
    composite = evaluator.provider
    assert composite.source == "station-model+open-meteo"
    assert composite.primary.source == "station-model"
    assert composite.fallback.source == "open-meteo"
