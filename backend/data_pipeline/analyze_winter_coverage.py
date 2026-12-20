
from pathlib import Path

import numpy as np
import pandas as pd


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parents[1]

RAW_DIR = BASE_DIR / "data" / "raw" / "iem_metar"
OUTPUT_DIR = BASE_DIR / "data" / "processed" / "winter_coverage"

CHUNK_SIZE = 200_000

# Stations selected for closer investigation:
# Core candidates
# Supplementary candidates
# Additional eastern IGP candidate
STATIONS = [
    "VIDP", "VIAR", "VILK", "VEBN", "VEPT",
    "VEGY", "VIDD", "VEGK", "VIAG", "VIGR",
    "VILD", "VICG", "VEAB",
    "VIJP", "VEKI",
]

# METAR visibility is reported in statute miles.
METRES_PER_MILE = 1609.344
LOW_VISIBILITY_METRES = 1000

# A low-visibility spell is broken if consecutive reports
# are more than 3 hours apart.
MAX_SPELL_GAP_HOURS = 3


# ---------------------------------------------------------
# LOAD DATA IN CHUNKS
# ---------------------------------------------------------

def load_station_data():
    files = sorted(RAW_DIR.glob("METAR_*.csv"))
    files = [f for f in files if f.stat().st_size > 100]

    if not files:
        raise FileNotFoundError(f"No METAR files found in {RAW_DIR}")

    print(f"Found {len(files)} METAR files.")

    # Store only timestamps and visibility values.
    # This keeps memory usage relatively low.
    collected = {
        station: {"timestamps": [], "visibility": []}
        for station in STATIONS
    }

    columns = ["station", "valid", "vsby"]

    for file in files:
        print(f"\nReading {file.name}...")

        for chunk in pd.read_csv(
            file,
            usecols=columns,
            chunksize=CHUNK_SIZE,
            low_memory=False,
        ):
            chunk["station"] = chunk["station"].astype(str).str.strip()
            chunk = chunk[chunk["station"].isin(STATIONS)]

            if chunk.empty:
                continue

            chunk["valid"] = pd.to_datetime(
    chunk["valid"],
    format="%Y-%m-%d %H:%M",
    errors="coerce",
    utc=True
)

            chunk["vsby"] = pd.to_numeric(
                chunk["vsby"],
                errors="coerce",
            )

            chunk = chunk.dropna(subset=["valid"])

            for station, group in chunk.groupby("station"):
                collected[station]["timestamps"].append(
    group["valid"].dt.as_unit("ns").astype("int64").to_numpy()
)
                collected[station]["visibility"].append(
                    group["vsby"].to_numpy(dtype=np.float32)
                )

    result = {}

    for station, values in collected.items():
        if not values["timestamps"]:
            print(f"WARNING: No records found for {station}")
            continue

        timestamps = np.concatenate(values["timestamps"])
        visibility = np.concatenate(values["visibility"])

        # Sort both arrays using the same timestamp ordering.
        order = np.argsort(timestamps)

        result[station] = pd.DataFrame({
        "timestamp": pd.to_datetime(
            timestamps[order],
            unit="ns",
            utc=True,
        ),
        "vsby_miles": visibility[order],
    })
        print(
    f"{station}: "
    f"{result[station]['timestamp'].min()} to "
    f"{result[station]['timestamp'].max()}"
)

        print(f"{station}: {len(result[station]):,} observations")

    return result


# ---------------------------------------------------------
# WINTER SEASON HELPERS
# ---------------------------------------------------------

def add_winter_fields(df):
    df = df.copy()

    df["month"] = df["timestamp"].dt.month
    df["hour_utc"] = df["timestamp"].dt.hour

    # November and December belong to the winter
    # beginning in that calendar year.
    # January and February belong to the previous year.
    df["winter_start_year"] = np.where(
        df["month"].isin([1, 2]),
        df["timestamp"].dt.year - 1,
        df["timestamp"].dt.year,
    )

    return df[df["month"].isin([11, 12, 1, 2])].copy()


# ---------------------------------------------------------
# REPORTING INTERVAL ANALYSIS
# ---------------------------------------------------------


def reporting_interval_summary(station, winter):
    all_intervals = []
    season_summaries = []

    for season, group in winter.groupby("winter_start_year"):
        timestamps = (
            group["timestamp"]
            .drop_duplicates()
            .sort_values()
        )

        if len(timestamps) < 2:
            continue

        intervals = (
            timestamps.diff()
            .dropna()
            .dt.total_seconds() / 60
        )

        all_intervals.extend(intervals.tolist())

        season_summaries.append({
            "season": int(season),
            "reports": len(timestamps),
            "median_interval_minutes": intervals.median(),
            "p90_interval_minutes": intervals.quantile(0.90),
            "gaps_over_1h": int((intervals > 60).sum()),
            "gaps_over_3h": int((intervals > 180).sum()),
            "gaps_over_6h": int((intervals > 360).sum()),
            "maximum_gap_hours": intervals.max() / 60,
        })

    if not all_intervals:
        return {
            "station": station,
            "winter_reports": len(winter),
            "median_interval_minutes": np.nan,
            "p90_interval_minutes": np.nan,
            "gaps_over_1h": 0,
            "gaps_over_3h": 0,
            "gaps_over_6h": 0,
            "maximum_gap_hours": np.nan,
        }

    intervals = pd.Series(all_intervals)

    return {
        "station": station,
        "winter_reports": len(winter),
        "median_interval_minutes": round(intervals.median(), 2),
        "p90_interval_minutes": round(intervals.quantile(0.90), 2),
        "gaps_over_1h": int((intervals > 60).sum()),
        "gaps_over_3h": int((intervals > 180).sum()),
        "gaps_over_6h": int((intervals > 360).sum()),
        "maximum_gap_hours": round(
            max(s["maximum_gap_hours"] for s in season_summaries), 2
        ),
    }


# ---------------------------------------------------------
# WINTER SEASON COVERAGE
# ---------------------------------------------------------

def season_coverage_summary(station, winter):
    rows = []

    for season, group in winter.groupby("winter_start_year"):
        month_counts = group.groupby("month").size()

        count_nov = int(month_counts.get(11, 0))
        count_dec = int(month_counts.get(12, 0))
        count_jan = int(month_counts.get(1, 0))
        count_feb = int(month_counts.get(2, 0))

        low_vis = (
            group["vsby_miles"] * METRES_PER_MILE
            <= LOW_VISIBILITY_METRES
        )

        rows.append({
            "station": station,
            "winter_season": f"{season}-{season + 1}",
            "nov_reports": count_nov,
            "dec_reports": count_dec,
            "jan_reports": count_jan,
            "feb_reports": count_feb,
            "months_present": int((month_counts > 0).sum()),
            "all_four_months_present": bool(
                all([count_nov > 0, count_dec > 0, count_jan > 0, count_feb > 0])
            ),
            "total_reports": len(group),
            "low_visibility_reports": int(low_vis.sum()),
            "low_visibility_percent": round(
                100 * low_vis.mean(), 2
            ),
        })

    return rows


# ---------------------------------------------------------
# MONTH / HOUR DISTRIBUTION
# ---------------------------------------------------------

def monthly_hourly_summary(station, winter):
    df = winter.copy()

    df["low_visibility"] = (
        df["vsby_miles"] * METRES_PER_MILE
        <= LOW_VISIBILITY_METRES
    )

    grouped = (
        df.groupby(["month", "hour_utc"])
        .agg(
            total_reports=("low_visibility", "size"),
            low_visibility_reports=("low_visibility", "sum"),
        )
        .reset_index()
    )

    grouped["station"] = station

    grouped["low_visibility_percent"] = (
        100
        * grouped["low_visibility_reports"]
        / grouped["total_reports"]
    ).round(2)

    return grouped


# ---------------------------------------------------------
# LOW-VISIBILITY SPELLS
# ---------------------------------------------------------

def find_low_visibility_spells(station, winter):
    df = winter.sort_values("timestamp").copy()

    # Remove duplicate timestamps for spell analysis.
    df = df.drop_duplicates(subset=["timestamp"])

    df["low_visibility"] = (
        df["vsby_miles"] * METRES_PER_MILE
        <= LOW_VISIBILITY_METRES
    )

    # Keep only low-visibility observations.
    low = df[df["low_visibility"]].copy()

    if low.empty:
        return []

    # A new spell begins if the previous low-visibility
    # report is too far away OR there was a normal-visibility
    # observation between the two low-visibility reports.
    low_timestamps = low["timestamp"].to_numpy()
    all_timestamps = df["timestamp"].to_numpy()
    all_low_flags = df["low_visibility"].to_numpy()

    low_positions = np.flatnonzero(all_low_flags)

    new_spell = np.ones(len(low), dtype=bool)

    for i in range(1, len(low_positions)):
        previous_position = low_positions[i - 1]
        current_position = low_positions[i]

        gap_hours = (
            low_timestamps[i] - low_timestamps[i - 1]
        ) / np.timedelta64(1, "h")

        intervening_normal_report = (
            current_position - previous_position > 1
        )

        if (
            gap_hours > MAX_SPELL_GAP_HOURS
            or intervening_normal_report
        ):
            new_spell[i] = True
        else:
            new_spell[i] = False

    low["spell_id"] = np.cumsum(new_spell)

    spells = []

    for spell_id, group in low.groupby("spell_id"):
        start = group["timestamp"].min()
        end = group["timestamp"].max()

        duration_hours = (
            end - start
        ).total_seconds() / 3600

        minimum_visibility = (
            group["vsby_miles"].min() * METRES_PER_MILE
        )

        spells.append({
            "station": station,
            "spell_id": int(spell_id),
            "start_utc": start,
            "end_utc": end,
            "duration_hours": round(duration_hours, 2),
            "number_of_low_visibility_reports": len(group),
            "minimum_visibility_metres": round(
                minimum_visibility, 1
            ),
        })

    return spells


# ---------------------------------------------------------
# MAIN
# ---------------------------------------------------------

def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    station_data = load_station_data()

    interval_results = []
    season_results = []
    hourly_results = []
    spell_results = []

    for station, df in station_data.items():
        print(f"\nAnalysing {station}...")

        winter = add_winter_fields(df)

        if winter.empty:
            print("No winter observations.")
            continue

        interval_results.append(
            reporting_interval_summary(station, winter)
        )

        season_results.extend(
            season_coverage_summary(station, winter)
        )

        hourly_results.append(
            monthly_hourly_summary(station, winter)
        )

        spell_results.extend(
            find_low_visibility_spells(station, winter)
        )

    # Save reports.
    pd.DataFrame(interval_results).to_csv(
        OUTPUT_DIR / "reporting_intervals.csv",
        index=False,
    )

    pd.DataFrame(season_results).to_csv(
        OUTPUT_DIR / "winter_season_coverage.csv",
        index=False,
    )

    if hourly_results:
        pd.concat(hourly_results, ignore_index=True).to_csv(
            OUTPUT_DIR / "monthly_hourly_low_visibility.csv",
            index=False,
        )

    pd.DataFrame(spell_results).to_csv(
        OUTPUT_DIR / "low_visibility_spells.csv",
        index=False,
    )

    print("\n========================================")
    print("WINTER COVERAGE ANALYSIS COMPLETE")
    print("========================================")
    print(f"Reports saved to: {OUTPUT_DIR}")


if __name__ == "__main__":
    main()
