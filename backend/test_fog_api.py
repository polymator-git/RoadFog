import numpy as np
import pandas as pd
import requests

from models.fog_predictor import FEATURES

DATA_PATH = "data/processed/training/fog_training_dataset.csv"
API_URL = "http://127.0.0.1:8000/api/predict-low-visibility"

LOOKBACK = 12
INTERVAL_MINUTES = 30
MAX_STALENESS_MINUTES = 20


def get_real_sequence():

    print("Loading historical dataset...")

    df = pd.read_csv(DATA_PATH)

    df["observation_time"] = pd.to_datetime(
        df["observation_time"], utc=True, errors="coerce"
    )

    df = df.dropna(subset=["observation_time"])

    offsets = (
        np.arange(LOOKBACK - 1, -1, -1)
        * INTERVAL_MINUTES * 60 * 1_000_000_000
    )

    max_age_ns = MAX_STALENESS_MINUTES * 60_000_000_000

    for station, group in df.groupby("station", sort=False):

        group = (
            group.sort_values("observation_time")
            .reset_index(drop=True)
        )

        times = (
            group["observation_time"]
            .dt.as_unit("ns")
            .astype("int64")
            .to_numpy()
        )

        if len(times) < LOOKBACK:
            continue

        # Search backwards for a valid 6-hour sequence.
        for end in range(len(times) - 1, LOOKBACK - 2, -1):

            slot_times = times[end] - offsets

            indices = (
                np.searchsorted(times, slot_times, side="right") - 1
            )

            if np.any(indices < 0):
                continue

            selected_times = times[indices]

            ages = slot_times - selected_times

            # Every observation must be at or before its slot
            # and no more than 20 minutes old.
            if not np.all((ages >= 0) & (ages <= max_age_ns)):
                continue

            selected = group.iloc[indices].copy()

            timestamps = selected["observation_time"].tolist()

            # Independent verification.
            for i in range(LOOKBACK):
                difference = slot_times[i] - selected_times[i]

                if difference < 0 or difference > max_age_ns:
                    raise ValueError("Invalid observation alignment.")

            observations = (
                selected[FEATURES]
                .replace([np.inf, -np.inf], np.nan)
            )

            payload = {
                "observations": (
                    observations.astype(object)
                    .where(pd.notna(observations), None)
                    .to_dict(orient="records")
                )
            }

            return station, timestamps, payload

    raise RuntimeError(
        "No valid 6-hour sequence found. "
        "The training dataset may not contain sufficiently frequent "
        "observations for this test."
    )


if __name__ == "__main__":

    station, timestamps, payload = get_real_sequence()

    print("\n========== INPUT VALIDATION ==========")
    print("Station:", station)

    for i, timestamp in enumerate(timestamps):
        print(f"Observation {i + 1:02d}: {timestamp}")

    print("\nTime differences:")

    for i in range(1, len(timestamps)):
        print(timestamps[i] - timestamps[i - 1])

    print("\nInput observations:", len(timestamps))
    print("Expected lookback:", LOOKBACK)

    print("\n========== API REQUEST ==========")

    response = requests.post(
        API_URL,
        json=payload,
        timeout=60
    )

    print("HTTP status:", response.status_code)

    response.raise_for_status()

    result = response.json()

    print("\n========== FOGROUTE PREDICTION ==========")

    for key, value in result.items():
        print(f"{key}: {value}")
