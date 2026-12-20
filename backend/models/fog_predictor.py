from pathlib import Path
import json
import os
import threading

import numpy as np
import pandas as pd
import xgboost as xgb


BASE_DIR = Path(__file__).resolve().parents[1]

MODEL_PATH = BASE_DIR / "models/trained/xgboost_30m_classification.json"
MEDIANS_PATH = BASE_DIR / "models/trained/xgboost_30m_feature_medians.json"
CALIBRATION_PATH = BASE_DIR / "models/trained/xgboost_30m_calibration.json"
THRESHOLD_PATH = BASE_DIR / "models/trained/xgboost_30m_decision_threshold.json"
RAW_PATH = BASE_DIR / "data/raw/iem_metar/METAR_2025_2026.csv"

LOOKBACK = 12
INTERVAL_MINUTES = 30
MAX_STALENESS_MINUTES = 20
EXPECTED_SPAN_MINUTES = (LOOKBACK - 1) * INTERVAL_MINUTES

METRES_PER_MILE = 1609.344
KNOTS_TO_MS = 0.514444

FEATURES = [
    "lat",
    "lon",
    "current_visibility_m",
    "temperature_c",
    "dewpoint_c",
    "dewpoint_depression_c",
    "relh",
    "wind_speed_ms",
    "wind_u",
    "wind_v",
    "p01i",
    "hour_sin",
    "hour_cos",
    "day_sin",
    "day_cos",
]

RAW_COLUMNS = [
    "station", "valid", "lat", "lon", "vsby",
    "tmpf", "dwpf", "relh", "sknt", "drct", "p01i"
]


class ObservationsUnavailable(RuntimeError):
    """The METAR file the station model reads is not on this server."""


def observations_path():
    configured = os.environ.get("FOGROUTE_METAR_CSV", "").strip()
    return Path(configured).expanduser() if configured else RAW_PATH


class FogPredictor:

    def __init__(self):

        # The native booster, so that inference does not need scikit-learn.
        self.model = xgb.Booster()
        self.model.load_model(str(MODEL_PATH))
        # Early stopping kept a few trees past the best round; like
        # XGBClassifier.predict_proba, use only those up to it.
        self.rounds = (0, int(self.model.attr("best_iteration") or -1) + 1)

        with open(MEDIANS_PATH) as f:
            medians = json.load(f)

        self.medians = pd.Series(medians)[FEATURES].astype(float)

        expected = LOOKBACK * len(FEATURES)

        if self.model.num_features() != expected:
            raise ValueError("Model input feature count mismatch.")

        # Keyed by (path, mtime): avoids re-reading and re-parsing the whole
        # METAR CSV (tens of MB, ~350ms) on every single query. A route
        # search can ask for the same or nearby stations hundreds of times
        # in one request; without this, that cost was paid every time.
        # Invalidated by mtime, not a time-based TTL, so a refreshed file is
        # never served stale.
        self._raw_cache: tuple[Path, float, pd.DataFrame] | None = None
        self._raw_cache_lock = threading.Lock()

        # Both optional: a model without them still predicts, just with the
        # raw (uncalibrated) score and the conventional 0.5 cutoff -- it must
        # never claim calibration or a validated threshold it doesn't have.
        self.calibration = None
        if CALIBRATION_PATH.exists():
            with open(CALIBRATION_PATH) as f:
                payload = json.load(f)
            self.calibration = (np.asarray(payload["x_thresholds"]), np.asarray(payload["y_thresholds"]))

        self.decision_threshold = 0.5
        if THRESHOLD_PATH.exists():
            with open(THRESHOLD_PATH) as f:
                self.decision_threshold = float(json.load(f)["threshold"])

    def _calibrate(self, probability):
        """Isotonic calibration fit on validation data only (see
        xgboost_30m_calibration.json's provenance in the training metadata),
        applied via plain interpolation so inference needs no scikit-learn."""
        if self.calibration is None:
            return probability
        x, y = self.calibration
        return float(np.interp(probability, x, y))

    def engineer_features(self, df):

        df = df.copy()

        df["valid"] = pd.to_datetime(
            df["valid"], utc=True, errors="coerce"
        )

        numeric = [
            "lat", "lon", "vsby", "tmpf", "dwpf",
            "relh", "sknt", "drct", "p01i"
        ]

        for col in numeric:
            df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df.dropna(
            subset=["station", "valid", "vsby", "lat", "lon"]
        )

        df["current_visibility_m"] = (
            df["vsby"] * METRES_PER_MILE
        )

        df["temperature_c"] = (
            df["tmpf"] - 32
        ) * 5 / 9

        df["dewpoint_c"] = (
            df["dwpf"] - 32
        ) * 5 / 9

        df["wind_speed_ms"] = (
            df["sknt"] * KNOTS_TO_MS
        )

        df.loc[
            ~df["current_visibility_m"].between(0, 16093.44),
            "current_visibility_m"
        ] = np.nan

        df.loc[
            ~df["temperature_c"].between(-80, 60),
            "temperature_c"
        ] = np.nan

        df.loc[
            ~df["dewpoint_c"].between(-80, 60),
            "dewpoint_c"
        ] = np.nan

        df.loc[
            ~df["relh"].between(0, 100),
            "relh"
        ] = np.nan

        df.loc[
            ~df["wind_speed_ms"].between(0, 80),
            "wind_speed_ms"
        ] = np.nan

        df.loc[
            ~df["drct"].between(0, 360),
            "drct"
        ] = np.nan

        df.loc[df["p01i"] < 0, "p01i"] = np.nan

        df["dewpoint_depression_c"] = (
            df["temperature_c"] - df["dewpoint_c"]
        )

        df.loc[
            df["dewpoint_depression_c"] < 0,
            "dewpoint_depression_c"
        ] = np.nan

        radians = np.deg2rad(df["drct"])

        df["wind_u"] = (
            -df["wind_speed_ms"] * np.sin(radians)
        )

        df["wind_v"] = (
            -df["wind_speed_ms"] * np.cos(radians)
        )

        hour = (
            df["valid"].dt.hour
            + df["valid"].dt.minute / 60
        )

        df["hour_sin"] = np.sin(2 * np.pi * hour / 24)
        df["hour_cos"] = np.cos(2 * np.pi * hour / 24)

        day = df["valid"].dt.day_of_year

        df["day_sin"] = np.sin(2 * np.pi * day / 365.25)
        df["day_cos"] = np.cos(2 * np.pi * day / 365.25)

        return df

    def _read_raw(self, path):
        mtime = path.stat().st_mtime
        with self._raw_cache_lock:
            if self._raw_cache is not None and self._raw_cache[0] == path and self._raw_cache[1] == mtime:
                return self._raw_cache[2]
            df = pd.read_csv(path, usecols=RAW_COLUMNS, low_memory=False)
            df["station"] = df["station"].astype(str).str.strip()
            self._raw_cache = (path, mtime, df)
            return df

    def load_station_data(self, station):

        path = observations_path()
        if not path.exists():
            raise ObservationsUnavailable(
                "no METAR observations on this server (see FOGROUTE_METAR_CSV)"
            )

        df = self._read_raw(path)

        df = df[df["station"] == station].copy()

        if df.empty:
            raise ValueError(f"No observations found for {station}")

        df = self.engineer_features(df)

        # Training drops rows whose current visibility is invalid after
        # physical-range checks. Keep inference preprocessing identical.
        df = df.dropna(subset=["current_visibility_m"])

        df = df.drop_duplicates(
            subset=["station", "valid"],
            keep="last"
        )

        return df.sort_values("valid").reset_index(drop=True)

    @staticmethod
    def _timestamp_ns(values):
        """Return timestamps in nanoseconds independent of pandas resolution."""
        return (
            pd.to_datetime(values, utc=True)
            .dt.as_unit("ns")
            .astype("int64")
            .to_numpy()
        )

    def _validate_sequence(self, sequence, station=None):
        if len(sequence) != LOOKBACK:
            raise ValueError(
                f"Invalid observation sequence for {station or 'station'}: "
                f"expected {LOOKBACK} observations, got {len(sequence)}."
            )

        times = self._timestamp_ns(sequence["valid"])
        if np.any(np.diff(times) <= 0):
            raise ValueError(
                f"Invalid observation sequence for {station or 'station'}: "
                "observations are not strictly chronological."
            )

        span_minutes = (times[-1] - times[0]) / (60 * 1_000_000_000)
        min_span = EXPECTED_SPAN_MINUTES - MAX_STALENESS_MINUTES
        if not min_span <= span_minutes <= EXPECTED_SPAN_MINUTES:
            raise ValueError(
                f"Invalid observation sequence for {station or 'station'}: "
                f"history spans {span_minutes:.1f} minutes; expected "
                f"approximately {EXPECTED_SPAN_MINUTES} minutes."
            )

        return sequence

    def build_latest_sequence(self, df):

        df = df.sort_values("valid").reset_index(drop=True)
        times = self._timestamp_ns(df["valid"])

        offsets = (
            np.arange(LOOKBACK - 1, -1, -1)
            * INTERVAL_MINUTES
            * 60_000_000_000
        )

        max_age = MAX_STALENESS_MINUTES * 60 * 1_000_000_000

        for end in range(len(times) - 1, LOOKBACK - 2, -1):

            slots = times[end] - offsets

            indices = (
                np.searchsorted(times, slots, side="right") - 1
            )

            if np.any(indices < 0):
                continue

            ages = slots - times[indices]

            if not np.all((ages >= 0) & (ages <= max_age)):
                continue

            selected = df.iloc[indices].copy()

            return self._validate_sequence(
                selected,
                station=selected["station"].iloc[0],
            )

        raise ValueError(
            f"No valid six-hour observation window found for "
            f"{df['station'].iloc[0]}. "
            "Need 12 half-hour slots with maximum 20-minute staleness."
        )

    def build_input_matrix(self, sequence):
        """Apply the training imputation and flatten features in model order."""
        values = (
            sequence[FEATURES]
            .replace([np.inf, -np.inf], np.nan)
            .fillna(self.medians)
            .to_numpy(dtype=np.float32)
        )
        return values.reshape(1, LOOKBACK * len(FEATURES))

    def predict_station(self, station):

        df = self.load_station_data(station)

        sequence = self.build_latest_sequence(df)

        matrix = self.build_input_matrix(sequence)

        raw_probability = float(
            self.model.predict(xgb.DMatrix(matrix), iteration_range=self.rounds)[0]
        )
        probability = self._calibrate(raw_probability)

        return {
            "station": station,
            "latest_observation": str(sequence["valid"].iloc[-1]),
            "history_start": str(sequence["valid"].iloc[0]),
            "prediction_horizon_minutes": 30,
            "low_visibility_probability": round(probability, 4),
            # Isotonic-calibrated on validation data only (see
            # models/trained/xgboost_30m_training_metadata.json) when a
            # calibration file is present; otherwise the model's raw,
            # class-weight-skewed ranking score, same as before.
            "probability_calibrated": self.calibration is not None,
            "decision_threshold": self.decision_threshold,
            "scope": "station",  # says nothing about roads away from it
            "used_for_routing": True,  # via pathfinding.station_model.StationModelPredictionProvider
            "observation_age_minutes": round(
                (pd.Timestamp.now(tz="UTC") - sequence["valid"].iloc[-1]).total_seconds() / 60
            ),
            "low_visibility_predicted": probability >= self.decision_threshold,
            "visibility_threshold_m": 1000,
            "model": "XGBoost",
            "input_observations": 12
        }


_predictor = None
_predictor_lock = threading.Lock()


def predict_station(station):

    global _predictor

    with _predictor_lock:
        if _predictor is None:
            _predictor = FogPredictor()

    return _predictor.predict_station(station)
