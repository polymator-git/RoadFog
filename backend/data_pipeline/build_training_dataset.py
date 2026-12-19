
from pathlib import Path
import gc

import numpy as np
import pandas as pd


# =========================================================
# CONFIGURATION
# =========================================================

BASE_DIR = Path(__file__).resolve().parents[1]

RAW_DIR = BASE_DIR / "data" / "raw" / "iem_metar"
OUTPUT_DIR = BASE_DIR / "data" / "processed" / "training"

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

OUTPUT_FILE = OUTPUT_DIR / "fog_training_dataset.csv"

STATIONS = [
    "VIDP",  # Delhi
    "VIAR",  # Amritsar
    "VILK",  # Lucknow
    "VEPT",  # Patna
    "VEBN",  # Varanasi
    "VEGY",  # Gaya
]

CHUNK_SIZE = 200_000

# Predict approximately 30 minutes ahead.
FORECAST_HORIZON = pd.Timedelta(minutes=30)

# Accept target observations within 10 minutes of the
# requested forecast time. Actual lead will be 20–40 min.
TARGET_TOLERANCE = pd.Timedelta(minutes=10)

METRES_PER_MILE = 1609.344
KNOTS_TO_MS = 0.514444


RAW_COLUMNS = [
    "station",
    "valid",
    "vsby",
    "tmpf",
    "dwpf",
    "relh",
    "sknt",
    "drct",
    "mslp",
    "p01i",
    "lat",
    "lon",
]


# =========================================================
# 1. LOAD RAW METAR DATA
# =========================================================

def load_data():

    files = sorted(RAW_DIR.glob("METAR_*.csv"))
    files = [f for f in files if f.stat().st_size > 100]

    if not files:
        raise FileNotFoundError(
            f"No usable METAR files found in {RAW_DIR}"
        )

    frames = []

    print(f"Found {len(files)} METAR files.")

    for file in files:

        print(f"\nReading {file.name}...")

        for chunk in pd.read_csv(
            file,
            usecols=lambda col: col in RAW_COLUMNS,
            chunksize=CHUNK_SIZE,
            low_memory=False,
        ):

            chunk["station"] = (
                chunk["station"]
                .astype(str)
                .str.strip()
            )

            chunk = chunk[
                chunk["station"].isin(STATIONS)
            ].copy()

            if chunk.empty:
                continue

            chunk["valid"] = pd.to_datetime(
                chunk["valid"],
                format="%Y-%m-%d %H:%M",
                errors="coerce",
                utc=True,
            )

            numeric_columns = [
                "vsby",
                "tmpf",
                "dwpf",
                "relh",
                "sknt",
                "drct",
                "mslp",
                "p01i",
                "lat",
                "lon",
            ]

            for col in numeric_columns:
                chunk[col] = pd.to_numeric(
                    chunk[col],
                    errors="coerce",
                )

            chunk = chunk.dropna(
                subset=["valid", "vsby", "lat", "lon"]
            )

            frames.append(chunk)

        print(f"Finished {file.name}")

    if not frames:
        raise ValueError("No usable observations found.")

    print("\nCombining observations...")

    df = pd.concat(frames, ignore_index=True)

    del frames
    gc.collect()

    df = df.drop_duplicates(
        subset=["station", "valid"],
        keep="last",
    )

    df = df.sort_values(
        ["station", "valid"]
    ).reset_index(drop=True)

    print(f"Loaded {len(df):,} observations.")

    return df


# =========================================================
# 2. CLEAN DATA AND CONVERT UNITS
# =========================================================

def clean_data(df):

    print("Cleaning observations and converting units...")

    df = df.copy()

    # Visibility: statute miles -> metres
    df["visibility_m"] = (
        df["vsby"] * METRES_PER_MILE
    )

    # Temperature: Fahrenheit -> Celsius
    df["temperature_c"] = (
        df["tmpf"] - 32
    ) * 5 / 9

    df["dewpoint_c"] = (
        df["dwpf"] - 32
    ) * 5 / 9

    # Wind speed: knots -> metres/second
    df["wind_speed_ms"] = (
        df["sknt"] * KNOTS_TO_MS
    )

    # Physical validity checks
    df.loc[
        ~df["visibility_m"].between(0, 16093.44),
        "visibility_m"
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

    df.loc[
        ~df["mslp"].between(800, 1100),
        "mslp"
    ] = np.nan

    df.loc[
        df["p01i"] < 0,
        "p01i"
    ] = np.nan

    # Dew-point depression
    df["dewpoint_depression_c"] = (
        df["temperature_c"] - df["dewpoint_c"]
    )

    df.loc[
        df["dewpoint_depression_c"] < 0,
        "dewpoint_depression_c"
    ] = np.nan

    # Wind vector components.
    # Meteorological direction describes where wind comes FROM.
    radians = np.deg2rad(df["drct"])

    df["wind_u"] = (
        -df["wind_speed_ms"] * np.sin(radians)
    )

    df["wind_v"] = (
        -df["wind_speed_ms"] * np.cos(radians)
    )

    # Cyclic hour features
    hour = (
        df["valid"].dt.hour
        + df["valid"].dt.minute / 60
    )

    df["hour_sin"] = np.sin(
        2 * np.pi * hour / 24
    )

    df["hour_cos"] = np.cos(
        2 * np.pi * hour / 24
    )

    # Cyclic day-of-year features
    day = df["valid"].dt.day_of_year

    df["day_sin"] = np.sin(
        2 * np.pi * day / 365.25
    )

    df["day_cos"] = np.cos(
        2 * np.pi * day / 365.25
    )

    return df


# =========================================================
# 3. CREATE 30-MINUTE FUTURE TARGETS
# =========================================================

def create_targets(df):

    print("\nCreating 30-minute forecast targets...")

    results = []

    for station, group in df.groupby("station"):

        print(f"Matching targets for {station}...")

        group = group.sort_values("valid").copy()

        future = group[
            ["valid", "visibility_m"]
        ].rename(
            columns={
                "valid": "target_valid",
                "visibility_m": "target_visibility_m",
            }
        )

        group["target_time"] = (
            group["valid"] + FORECAST_HORIZON
        )

        # Find the closest actual observation to t + 30 minutes.
        # The target must be within +/- 10 minutes of target_time.
        matched = pd.merge_asof(
            group.sort_values("target_time"),
            future.sort_values("target_valid"),
            left_on="target_time",
            right_on="target_valid",
            direction="nearest",
            tolerance=TARGET_TOLERANCE,
        )

        matched = matched.dropna(
            subset=["target_valid", "target_visibility_m"]
        )

        matched["lead_minutes"] = (
            matched["target_valid"] - matched["valid"]
        ).dt.total_seconds() / 60

        # Reject matches before the original observation.
        matched = matched[
            (matched["lead_minutes"] >= 20) &
            (matched["lead_minutes"] <= 40)
        ].copy()

        results.append(matched)

    if not results:
        raise ValueError("No future targets could be generated.")

    result = pd.concat(results, ignore_index=True)

    result = result.dropna(
        subset=["target_visibility_m"]
    )

    # Low visibility proxy, not confirmed meteorological fog.
    result["target_low_visibility"] = (
        result["target_visibility_m"] < 1000
    ).astype(int)

    result = result.sort_values(
        ["station", "valid"]
    ).reset_index(drop=True)

    print(f"Valid target pairs: {len(result):,}")

    return result


# =========================================================
# 4. BUILD FINAL TRAINING DATASET
# =========================================================

def build_final_dataset(df):

    feature_columns = [
        "station",
        "lat",
        "lon",
        "visibility_m",
        "temperature_c",
        "dewpoint_c",
        "dewpoint_depression_c",
        "relh",
        "wind_speed_ms",
        "wind_u",
        "wind_v",
        "mslp",
        "p01i",
        "hour_sin",
        "hour_cos",
        "day_sin",
        "day_cos",
    ]

    target_columns = [
        "target_visibility_m",
        "target_low_visibility",
        "lead_minutes",
    ]

    final = df[
        ["valid"] + feature_columns + target_columns
    ].copy()

    final = final.rename(
        columns={
            "valid": "observation_time",
            "visibility_m": "current_visibility_m",
        }
    )

    final = final.sort_values(
        ["station", "observation_time"]
    ).reset_index(drop=True)

    return final


# =========================================================
# 5. DATASET REPORT
# =========================================================

def report_dataset(df):

    print("\n" + "=" * 55)
    print("FOGROUTE DATASET BUILD COMPLETE")
    print("=" * 55)

    print(f"\nTotal rows: {len(df):,}")
    print(f"Stations: {df['station'].nunique()}")

    print("\nRows per station:")
    print(df.groupby("station").size().to_string())

    print("\nObservation time range:")
    print(df["observation_time"].min())
    print("to")
    print(df["observation_time"].max())

    print("\nActual forecast lead-time distribution:")
    print(df["lead_minutes"].describe().to_string())

    print("\nLow-visibility distribution:")
    print(
        df["target_low_visibility"]
        .value_counts(normalize=True)
        .rename("proportion")
        .to_string()
    )

    print("\nMissing feature percentages:")

    print(
        (df.isna().mean() * 100)
        .sort_values(ascending=False)
        .round(2)
        .to_string()
    )

    print(f"\nSaved to: {OUTPUT_FILE}")


# =========================================================
# MAIN
# =========================================================

def main():

    print("\nFOGROUTE 30-MINUTE TRAINING DATA PIPELINE")
    print("=" * 55)

    df = load_data()

    df = clean_data(df)

    df = create_targets(df)

    final = build_final_dataset(df)

    final.to_csv(
        OUTPUT_FILE,
        index=False,
    )

    report_dataset(final)

    print("\nDataset ready for multivariate sequence training.")


if __name__ == "__main__":
    main()
