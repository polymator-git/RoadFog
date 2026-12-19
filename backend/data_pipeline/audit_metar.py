
from pathlib import Path
import pandas as pd

# --------------------------------------------------
# CONFIGURATION
# --------------------------------------------------

DATA_DIR = Path("data/raw/iem_metar")
OUTPUT_DIR = Path("data/processed/audit")
CHUNK_SIZE = 200_000

METERS_PER_MILE = 1609.344

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

# --------------------------------------------------
# AGGREGATORS
# --------------------------------------------------

total_rows = 0
total_valid_timestamps = 0
total_missing_visibility = 0
total_invalid_visibility = 0
total_duplicates_within_chunks = 0

missing_counts = {}
station_stats = {}
year_counts = {}

visibility_counts = {
    "no_fog": 0,
    "shallow": 0,
    "moderate": 0,
    "dense": 0,
    "very_dense": 0,
}

all_columns = set()

# --------------------------------------------------
# FIND INPUT FILES
# --------------------------------------------------

files = sorted(
    f for f in DATA_DIR.glob("METAR_*.csv")
    if f.is_file() and f.stat().st_size > 100
)

if not files:
    raise FileNotFoundError(
        f"No non-empty METAR files found in {DATA_DIR}"
    )

print("=" * 60)
print("FOGROUTE - METAR DATA QUALITY AUDIT")
print("=" * 60)

print(f"Files found: {len(files)}")
print(f"Chunk size: {CHUNK_SIZE:,}")
print()

# --------------------------------------------------
# PROCESS FILES IN CHUNKS
# --------------------------------------------------

for file_number, file_path in enumerate(files, start=1):

    print(f"[{file_number}/{len(files)}] Auditing {file_path.name}")

    file_rows = 0

    for df in pd.read_csv(
        file_path,
        chunksize=CHUNK_SIZE,
        low_memory=False,
    ):

        rows = len(df)
        total_rows += rows
        file_rows += rows

        all_columns.update(df.columns)

        # ------------------------------
        # MISSING VALUES
        # ------------------------------

        for column in df.columns:
            missing_counts[column] = (
                missing_counts.get(column, 0)
                + int(df[column].isna().sum())
            )

        # ------------------------------
        # TIMESTAMP PROCESSING
        # ------------------------------

        if "valid" not in df.columns:
            raise ValueError("Missing required column: valid")

        timestamps = pd.to_datetime(
            df["valid"],
            errors="coerce",
            utc=True,
        )

        valid_timestamp_mask = timestamps.notna()
        total_valid_timestamps += int(valid_timestamp_mask.sum())

        # ------------------------------
        # DUPLICATE CHECK
        # Within each chunk
        # ------------------------------

        if {"station", "valid"}.issubset(df.columns):
            duplicate_mask = df.duplicated(
                subset=["station", "valid"],
                keep="first",
            )
            total_duplicates_within_chunks += int(
                duplicate_mask.sum()
            )

        # ------------------------------
        # STATION STATISTICS
        # ------------------------------

        if "station" in df.columns:

            for station, group in df.groupby("station", dropna=False):

                station = str(station)

                if station not in station_stats:
                    station_stats[station] = {
                        "observations": 0,
                        "first_observation": None,
                        "last_observation": None,
                    }

                stats = station_stats[station]
                stats["observations"] += len(group)

                group_times = timestamps.loc[group.index].dropna()

                if not group_times.empty:
                    first_time = group_times.min()
                    last_time = group_times.max()

                    if (
                        stats["first_observation"] is None
                        or first_time < stats["first_observation"]
                    ):
                        stats["first_observation"] = first_time

                    if (
                        stats["last_observation"] is None
                        or last_time > stats["last_observation"]
                    ):
                        stats["last_observation"] = last_time

        # ------------------------------
        # YEAR STATISTICS
        # ------------------------------

        years = timestamps.dt.year.dropna()

        for year, count in years.value_counts().items():
            year = int(year)
            year_counts[year] = (
                year_counts.get(year, 0) + int(count)
            )

        # ------------------------------
        # VISIBILITY PROCESSING
        # ------------------------------

        if "vsby" not in df.columns:
            raise ValueError("Missing required column: vsby")

        visibility_miles = pd.to_numeric(
            df["vsby"],
            errors="coerce",
        )

        missing_visibility = visibility_miles.isna()
        total_missing_visibility += int(missing_visibility.sum())

        invalid_visibility = (
            visibility_miles.notna()
            & (visibility_miles < 0)
        )
        total_invalid_visibility += int(invalid_visibility.sum())

        # Convert statute miles to metres
        visibility_m = visibility_miles * METERS_PER_MILE

        usable_visibility = visibility_m[
            visibility_m.notna()
            & (visibility_m >= 0)
        ]

        # Categories based on the IIT Kanpur study
        visibility_counts["no_fog"] += int(
            (usable_visibility > 1000).sum()
        )

        visibility_counts["shallow"] += int(
            (
                (usable_visibility > 500)
                & (usable_visibility <= 1000)
            ).sum()
        )

        visibility_counts["moderate"] += int(
            (
                (usable_visibility > 200)
                & (usable_visibility <= 500)
            ).sum()
        )

        visibility_counts["dense"] += int(
            (
                (usable_visibility > 50)
                & (usable_visibility <= 200)
            ).sum()
        )

        visibility_counts["very_dense"] += int(
            (usable_visibility <= 50).sum()
        )

    print(f"    Rows processed: {file_rows:,}")

# --------------------------------------------------
# CREATE REPORTS
# --------------------------------------------------

missing_report = pd.DataFrame([
    {
        "column": column,
        "missing_count": missing_counts.get(column, 0),
        "missing_percent": (
            missing_counts.get(column, 0) / total_rows * 100
            if total_rows else 0
        ),
    }
    for column in sorted(all_columns)
]).sort_values("missing_percent", ascending=False)

station_report_rows = []

for station, stats in station_stats.items():

    first = stats["first_observation"]
    last = stats["last_observation"]
    count = stats["observations"]

    span_days = (
        (last - first).total_seconds() / 86400
        if first is not None and last is not None
        else None
    )

    average_interval_hours = (
        (span_days * 24) / (count - 1)
        if span_days is not None and count > 1
        else None
    )

    station_report_rows.append({
        "station": station,
        "observations": count,
        "first_observation": first,
        "last_observation": last,
        "span_days": span_days,
        "estimated_average_interval_hours": average_interval_hours,
    })

station_report = pd.DataFrame(station_report_rows)

year_report = pd.DataFrame([
    {"year": year, "observations": count}
    for year, count in sorted(year_counts.items())
])

visibility_report = pd.DataFrame([
    {
        "category": category,
        "observations": count,
    }
    for category, count in visibility_counts.items()
])

# Save CSV reports
missing_report.to_csv(
    OUTPUT_DIR / "missing_values.csv",
    index=False,
)

station_report.sort_values(
    "observations",
    ascending=False,
).to_csv(
    OUTPUT_DIR / "station_summary.csv",
    index=False,
)

year_report.to_csv(
    OUTPUT_DIR / "year_summary.csv",
    index=False,
)

visibility_report.to_csv(
    OUTPUT_DIR / "visibility_summary.csv",
    index=False,
)

# --------------------------------------------------
# PRINT SUMMARY
# --------------------------------------------------

print("\n" + "=" * 60)
print("AUDIT COMPLETE")
print("=" * 60)

print(f"Total observations: {total_rows:,}")
print(f"Valid timestamps: {total_valid_timestamps:,}")
print(f"Stations found: {len(station_stats)}")
print(f"Years found: {len(year_counts)}")

print(
    f"Missing visibility: {total_missing_visibility:,} "
    f"({total_missing_visibility / total_rows * 100:.2f}%)"
)

print(f"Invalid negative visibility: {total_invalid_visibility:,}")

print(
    "Duplicate station/timestamps within individual chunks: "
    f"{total_duplicates_within_chunks:,}"
)

print("\nVISIBILITY DISTRIBUTION")

for category, count in visibility_counts.items():
    print(f"{category:15} {count:12,}")

usable_count = sum(visibility_counts.values())

fog_count = (
    visibility_counts["shallow"]
    + visibility_counts["moderate"]
    + visibility_counts["dense"]
    + visibility_counts["very_dense"]
)

print(f"\nUsable visibility observations: {usable_count:,}")
print(f"Visibility below/equal to 1000m: {fog_count:,}")

if usable_count:
    print(
        f"Fog-threshold observations: "
        f"{fog_count / usable_count * 100:.2f}%"
    )

print("\nTOP 10 STATIONS BY OBSERVATION COUNT")

print(
    station_report.sort_values(
        "observations",
        ascending=False,
    ).head(10).to_string(index=False)
)

print("\nREPORTS SAVED TO:")
print(OUTPUT_DIR.resolve())
