"""StationModelPredictionProvider / FallbackPredictionProvider (pathfinding/station_model.py).

Everything here is synthetic: a fake roster, a fake predict_station_fn, and a
fake fallback provider. No real METAR data, no real trained model, no network
-- these tests check the IDW/horizon/fallback mechanics in isolation, which is
exactly what's testable before real station data exists (see the approved
plan at .claude/plans/dreamy-foraging-key.md).
"""
from datetime import datetime, timedelta, timezone

import pytest

from pathfinding.forecast import FogPrediction, PredictionQuery
from pathfinding.schemas import Coordinate
from pathfinding.station_model import FallbackPredictionProvider, Station, StationModelPredictionProvider

NOW = datetime(2026, 12, 19, 8, 0, tzinfo=timezone.utc)

ROSTER = [
    Station("VIDP", Coordinate(28.5665, 77.1031)),   # Delhi
    Station("VILK", Coordinate(26.7606, 80.8893)),   # Lucknow
    Station("VOHS", Coordinate(17.2403, 78.4294)),   # Hyderabad, far away
]


def make_predict_fn(by_station):
    """``by_station``: station_id -> dict (the shape FogPredictor.predict_station returns),
    or a callable raising, to simulate ObservationsUnavailable/ValueError."""
    def fn(station_id):
        entry = by_station.get(station_id)
        if entry is None:
            raise ValueError(f"No observations found for {station_id}")
        if callable(entry):
            return entry()
        return entry
    return fn


def result(probability, latest=NOW):
    return {"station": "x", "latest_observation": latest.isoformat(), "history_start": "",
            "prediction_horizon_minutes": 30, "low_visibility_probability": probability,
            "probability_calibrated": False, "scope": "station", "used_for_routing": False,
            "observation_age_minutes": 0, "low_visibility_predicted": probability >= 0.5,
            "visibility_threshold_m": 1000, "model": "XGBoost", "input_observations": 12}


class FakeFallback:
    source = "open-meteo"
    units = "heuristic fog-seconds"
    synthetic = False

    def __init__(self):
        self.calls = []

    def predict_batch(self, queries):
        self.calls.append(list(queries))
        return [FogPrediction(q.time, self.source, risk_score=5.0, status="ok") for q in queries]


# --- 1. a station close by, fresh, within horizon: answered by the model ----

def test_nearby_fresh_station_is_answered_by_the_model():
    predict_fn = make_predict_fn({"VIDP": result(0.8)})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn)
    query = PredictionQuery(28.60, 77.20, NOW + timedelta(minutes=10))  # near Delhi, 10 min after the observation
    answer = provider.predict_batch([query])[0]
    assert answer.status == "ok"
    assert answer.source == "station-model"
    assert answer.risk_score == pytest.approx(80.0)
    assert answer.confidence is not None and answer.confidence > 0.8  # close to the station, well under max_distance_km


# --- 2. no station within range: honestly unavailable, not a crash ---------

def test_no_station_within_range_is_unavailable():
    predict_fn = make_predict_fn({})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn, max_distance_km=50.0)
    query = PredictionQuery(10.0, 76.0, NOW)  # far from every roster station
    answer = provider.predict_batch([query])[0]
    assert answer.status == "unavailable"
    assert provider.stats["no_station_nearby"] == 1


# --- 3. query beyond the model's 30-minute horizon: unavailable, not a guess

def test_query_beyond_horizon_is_unavailable():
    predict_fn = make_predict_fn({"VIDP": result(0.8, latest=NOW)})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn, horizon_minutes=30.0)
    query = PredictionQuery(28.60, 77.20, NOW + timedelta(hours=3))  # 3h later: the 30-min model can't speak to this
    answer = provider.predict_batch([query])[0]
    assert answer.status == "unavailable"
    assert provider.stats["outside_horizon"] == 1


def test_query_before_the_observation_is_also_unavailable():
    """A query earlier than the station's latest observation is not a valid
    use of a forward-looking model either (negative "age" would otherwise
    silently pass the horizon check)."""
    predict_fn = make_predict_fn({"VIDP": result(0.8, latest=NOW)})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn)
    query = PredictionQuery(28.60, 77.20, NOW - timedelta(minutes=10))
    answer = provider.predict_batch([query])[0]
    assert answer.status == "unavailable"


# --- 4. a station with a data problem is skipped, not a crash --------------

def test_station_with_no_data_is_skipped_not_fatal():
    def boom():
        raise RuntimeError("no METAR observations on this server")
    predict_fn = make_predict_fn({"VIDP": boom, "VILK": result(0.6)})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn, max_distance_km=500.0)
    query = PredictionQuery(27.5, 79.0, NOW + timedelta(minutes=5))  # between Delhi and Lucknow
    answer = provider.predict_batch([query])[0]
    assert answer.status == "ok"  # Lucknow still answered, even though Delhi errored
    assert provider.stats["station_errors"] == 1


# --- 5. IDW blending across two usable nearby stations ---------------------

def test_blends_across_multiple_usable_stations_by_distance():
    predict_fn = make_predict_fn({"VIDP": result(0.9), "VILK": result(0.1)})
    provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn, max_distance_km=500.0,
                                              neighbours=2)
    # A point roughly between Delhi (0.9) and Lucknow (0.1), closer to Delhi.
    query = PredictionQuery(27.8, 78.5, NOW + timedelta(minutes=5))
    answer = provider.predict_batch([query])[0]
    assert answer.status == "ok"
    assert 10.0 < answer.risk_score < 90.0  # a real blend, not just one station's value
    assert answer.risk_score > 50.0  # closer to Delhi (0.9), so weighted toward it


# --- 6. FallbackPredictionProvider: unavailable queries go to the fallback -

def test_fallback_answers_what_the_station_model_cannot():
    predict_fn = make_predict_fn({"VIDP": result(0.8, latest=NOW)})
    station_provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn)
    fallback = FakeFallback()
    composite = FallbackPredictionProvider(station_provider, fallback)

    near_and_fresh = PredictionQuery(28.60, 77.20, NOW + timedelta(minutes=5))   # station model can answer
    far_away = PredictionQuery(10.0, 76.0, NOW + timedelta(minutes=5))           # no station nearby
    beyond_horizon = PredictionQuery(28.60, 77.20, NOW + timedelta(hours=5))     # station model's horizon too short

    answers = composite.predict_batch([near_and_fresh, far_away, beyond_horizon])
    assert answers[0].source == "station-model" and answers[0].status == "ok"
    assert answers[1].source == "open-meteo" and answers[1].status == "ok"
    assert answers[2].source == "open-meteo" and answers[2].status == "ok"
    assert composite.stats == {"from_primary": 1, "from_fallback": 2}
    assert len(fallback.calls[0]) == 2  # only the 2 deferred queries were re-asked, not all 3


def test_fallback_never_blends_a_single_query_across_both_sources():
    """Each query's final answer must come wholly from one provider -- no
    partial mixing of a 'maybe' station-model value with a fallback value."""
    predict_fn = make_predict_fn({"VIDP": result(0.8, latest=NOW)})
    station_provider = StationModelPredictionProvider(ROSTER, predict_station_fn=predict_fn)
    fallback = FakeFallback()
    composite = FallbackPredictionProvider(station_provider, fallback)
    query = PredictionQuery(28.60, 77.20, NOW + timedelta(minutes=5))
    answer = composite.predict_batch([query])[0]
    assert answer.source in ("station-model", "open-meteo")  # never a combined/third source string


def test_composite_synthetic_flag_reflects_both_sources():
    predict_fn = make_predict_fn({})
    station_provider = StationModelPredictionProvider([], predict_station_fn=predict_fn)
    fallback = FakeFallback()
    composite = FallbackPredictionProvider(station_provider, fallback)
    assert composite.synthetic is False  # fallback (open-meteo) is real, so the composite must not claim synthetic


def test_composite_coverage_matches_the_fallbacks_wider_horizon():
    class WithCoverage(FakeFallback):
        def coverage(self):
            return (NOW, NOW + timedelta(days=7))
    predict_fn = make_predict_fn({})
    station_provider = StationModelPredictionProvider([], predict_station_fn=predict_fn)
    composite = FallbackPredictionProvider(station_provider, WithCoverage())
    assert composite.coverage() == (NOW, NOW + timedelta(days=7))


def test_empty_roster_degrades_to_always_deferring_to_fallback():
    """The exact state today, before any real station roster/METAR data has
    been fetched: the station model answers nothing, and selecting it behaves
    identically to the plain fallback provider -- never a crash, never a
    silently-wrong 'clear'."""
    predict_fn = make_predict_fn({})
    station_provider = StationModelPredictionProvider([], predict_station_fn=predict_fn)
    fallback = FakeFallback()
    composite = FallbackPredictionProvider(station_provider, fallback)
    queries = [PredictionQuery(28.6, 77.2, NOW), PredictionQuery(10.0, 76.0, NOW)]
    answers = composite.predict_batch(queries)
    assert all(a.source == "open-meteo" and a.status == "ok" for a in answers)
    assert composite.stats == {"from_primary": 0, "from_fallback": 2}
