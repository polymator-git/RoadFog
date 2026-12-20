"""Step 4 verification: REAL trained-model predictions, from REAL METAR data,
actually reach the routing cost function with meaningfully different values --
not a synthetic fixture standing in for this.

Skipped if the real data this session fetched/located isn't present (a fresh
checkout, or before data_pipeline/build_training_dataset.py + train_xgboost_30m.py
have been run) -- never silently substituted with a fixture standing in for it.

Deliberately avoids constructing any network-capable provider (no
OpenMeteoPredictionProvider here) -- the claim under test is narrower and
doesn't need it: that two real stations' real predictions differ, and that
difference reaches combined_fog_seconds (the cost function routing actually
uses for this exposure model). The fallback-dispatch behaviour itself is
already covered, with a mocked fallback, in test_station_model_provider.py.
"""
from datetime import timedelta, timezone, datetime as dt
from pathlib import Path

import pytest

from models.fog_predictor import predict_station
from pathfinding.environment import combined_fog_seconds
from pathfinding.forecast import FogPrediction

BACKEND = Path(__file__).resolve().parents[1]
ROSTER_PATH = BACKEND / "data" / "raw" / "north_india_stations.csv"
METAR_PATH = BACKEND / "data" / "raw" / "iem_metar" / "METAR_2025_2026.csv"
MODEL_PATH = BACKEND / "models" / "trained" / "xgboost_30m_classification.json"

pytestmark = pytest.mark.skipif(
    not (ROSTER_PATH.exists() and METAR_PATH.exists() and MODEL_PATH.exists()),
    reason="real roster/METAR/model artifacts not present in this checkout")


@pytest.fixture(scope="module")
def real_station_predictions():
    """Calls the real trained model, via the real METAR data, exactly once per
    station for this whole file (predict_station() re-reads the CSV each call,
    which is slow at full scale -- no need to pay that cost more than once)."""
    return {"VILK": predict_station("VILK"), "VIAR": predict_station("VIAR")}


def test_real_model_predicts_meaningfully_different_risk_at_two_real_stations(real_station_predictions):
    lucknow, amritsar = real_station_predictions["VILK"], real_station_predictions["VIAR"]
    assert lucknow["low_visibility_probability"] != amritsar["low_visibility_probability"]
    assert lucknow["probability_calibrated"] == amritsar["probability_calibrated"]  # both from the same model


def test_real_predictions_reach_the_cost_function_with_the_correct_ordering(real_station_predictions):
    """This is the actual claim step 4 needs: the real model's output, once
    turned into a FogPrediction (as StationModelPredictionProvider does) and
    costed by the same exposure_of function routing uses, produces a higher
    cost for whichever real station the model scored as higher-risk -- not
    an arbitrary or collapsed value."""
    lucknow, amritsar = real_station_predictions["VILK"], real_station_predictions["VIAR"]
    when = dt(2026, 12, 17, 22, 45, tzinfo=timezone.utc)

    lucknow_prediction = FogPrediction(when, "station-model",
                                       risk_score=round(lucknow["low_visibility_probability"] * 100, 2), status="ok")
    amritsar_prediction = FogPrediction(when, "station-model",
                                        risk_score=round(amritsar["low_visibility_probability"] * 100, 2),
                                        status="ok")

    seconds = 300.0  # a 5-minute traversal
    lucknow_cost = combined_fog_seconds(lucknow_prediction, seconds)
    amritsar_cost = combined_fog_seconds(amritsar_prediction, seconds)

    assert lucknow_cost is not None and amritsar_cost is not None
    assert lucknow_cost != amritsar_cost
    higher_risk = "VILK" if lucknow["low_visibility_probability"] > amritsar["low_visibility_probability"] else "VIAR"
    higher_cost, lower_cost = (lucknow_cost, amritsar_cost) if higher_risk == "VILK" else (amritsar_cost, lucknow_cost)
    assert higher_cost > lower_cost, "the real station the model scored riskier must cost more, not just differ"
