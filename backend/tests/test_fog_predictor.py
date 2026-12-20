import unittest

import numpy as np
import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("xgboost")

from models.fog_predictor import (
    observations_path,
    FEATURES,
    LOOKBACK,
    FogPredictor,
)


def make_engineered_sequence(times=None):
    if times is None:
        times = pd.date_range(
            "2026-12-17 17:00", periods=LOOKBACK, freq="30min", tz="UTC"
        )

    raw = pd.DataFrame({
        "station": "VIDP",
        "valid": times,
        "lat": 28.5667,
        "lon": 77.1167,
        "vsby": np.arange(10, 10 + LOOKBACK, dtype=float),
        "tmpf": 80.0,
        "dwpf": 65.0,
        "relh": 60.0,
        "sknt": 5.0,
        "drct": 180.0,
        "p01i": 0.0,
    })
    predictor = FogPredictor.__new__(FogPredictor)
    return predictor, predictor.engineer_features(raw)


class FogPredictorTests(unittest.TestCase):
    def test_build_latest_sequence_is_chronological_and_six_hours(self):
        predictor, df = make_engineered_sequence()

        sequence = predictor.build_latest_sequence(df)

        self.assertEqual(len(sequence), LOOKBACK)
        self.assertTrue(sequence["valid"].is_monotonic_increasing)
        self.assertEqual(
            sequence["valid"].iloc[-1] - sequence["valid"].iloc[0],
            pd.Timedelta(minutes=330),
        )


    def test_invalid_months_long_sequence_is_rejected(self):
        predictor, df = make_engineered_sequence(
            pd.date_range("2026-01-01", periods=LOOKBACK, freq="21D", tz="UTC")
        )

        with self.assertRaisesRegex(ValueError, "No valid six-hour observation window"):
            predictor.build_latest_sequence(df)


    def test_feature_order_and_training_median_imputation(self):
        predictor, df = make_engineered_sequence()
        predictor.medians = pd.Series(1000.0, index=FEATURES)
        df.loc[df.index[0], "dewpoint_c"] = np.nan

        matrix = predictor.build_input_matrix(df)

        self.assertEqual(matrix.shape, (1, LOOKBACK * len(FEATURES)))
        first_row = matrix[0, :len(FEATURES)]
        self.assertAlmostEqual(first_row[0], df.loc[0, "lat"], places=5)
        self.assertAlmostEqual(first_row[1], df.loc[0, "lon"], places=5)
        self.assertAlmostEqual(first_row[2], df.loc[0, "current_visibility_m"], places=3)
        self.assertEqual(first_row[FEATURES.index("dewpoint_c")], 1000.0)


    @unittest.skipUnless(observations_path().exists(), "needs the METAR observations file")
    def test_vidp_prediction_output(self):
        predictor = FogPredictor()
        result = predictor.predict_station("VIDP")

        self.assertEqual(result["station"], "VIDP")
        self.assertEqual(result["input_observations"], LOOKBACK)
        self.assertTrue(0.0 <= result["low_visibility_probability"] <= 1.0)
        self.assertEqual(result["prediction_horizon_minutes"], 30)
        start = pd.Timestamp(result["history_start"])
        latest = pd.Timestamp(result["latest_observation"])
        self.assertGreaterEqual(latest - start, pd.Timedelta(minutes=310))
        self.assertLessEqual(latest - start, pd.Timedelta(minutes=330))


if __name__ == "__main__":
    unittest.main()
