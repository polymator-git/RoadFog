
from pathlib import Path
import pandas as pd

# ==================================================
# FOGROUTE - IGP STATION ANALYSIS
# ==================================================

DATA_DIR = Path("data/raw/iem_metar")
INVENTORY_FILE = Path("data/raw/north_india_stations.csv")
OUTPUT_DIR = Path("data/processed/station_analysis")

CHUNK_SIZE = 200_000
METERS_PER_MILE = 1609.344
FOG_THRESHOLD_M = 1000

# These are candidates, not final geographical labels.
CORE_CANDIDATES = {
    "VIDP",  # Delhi IGI
    "VIDD",  # Delhi
    "VIAR",  # Amritsar
    "VICG",  # Chandigarh
    "VIAG",  # Agra
    "VIGR",  # Gwalior
    "VILK",  # Lucknow
    "VEBN",  # Varanasi
    "VEGK",  # Gorakhpur
    "VEPT",  # Patna
    "VEGY",  # Gaya
    "VEAB",  # Prayagraj
    "VILD",  # Ludhiana
}

BOUNDARY_CANDIDATES = {
    "VIJP",  # Jaipur
    "VIBK",  # Bikaner
    "VIBY",  # Bareilly
    "VIMB",  # Moradabad
    "VIND",  # Noida
    "VISP",  # Saharanpur
    "VIDN",  # Dehradun
    "VIGG",  # Kangra
    "VERC",  # Ranchi
    "VEDG",  # Durgapur
    "VEBD",  # Bagdogra
    "VECO",  # Cooch Behar
    "VEDO",  # Deoghar
    "VEKO",  # Unknown station name in inventory
    "VERW",  # Rewa
    "VECT",  # Chitrakoot
    "VIKG",  # Kishangarh
    "VIPT",  # Nainital
    "VIJU",  # Jammu
}

# ==================================================
# INITIALISE
# ==================================================

OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

files = sorted(
    f for f in DATA_DIR.glob("METAR_*.csv")
    if f.is_file() and f.stat().st_size > 100
)

if not files:
    raise FileNotFoundError("No historical METAR files found.")

inventory = pd.read_csv(INVENTORY_FILE)

inventory = inventory.drop_duplicates(subset="stid")

station_metadata = inventory.set_index("stid").to_dict("index")

stats = {}

def get_station_stats(station):
    if station not in stats:
        stats[station] = {
            "total_observations": 0,
            "valid_timestamps": 0,
            "valid_visibility": 0,
            "missing_visibility": 0,
            "invalid_visibility": 0,
            "fog_observations": 0,
            "winter_observations": 0,
            "winter_valid_visibility": 0,
            "winter_fog_observations": 0,
            "years": set(),
            "winter_seasons": set(),
            "winter_fog_seasons": set(),
            "first_observation": None,
            "last_observation": None,
        }

    return stats[station]


# ==================================================
# PROCESS RAW DATA
# ==================================================

print("=" * 65)
print("FOGROUTE - IGP STATION ANALYSIS")
print("=" * 65)
print(f"Files: {len(files)}")
print()

for file_number, file_path in enumerate(files, start=1):

    print(f"[{file_number}/{len(files)}] {file_path.name}")

    for df in pd.read_csv(
        file_path,
        chunksize=CHUNK_SIZE,
        low_memory=False,
        usecols=["station", "valid", "vsby"],
    ):

        df["station"] = df["station"].astype("string").str.strip()

        timestamps = pd.to_datetime(
            df["valid"],
            errors="coerce",
            utc=True,
        )

        visibility_miles = pd.to_numeric(
            df["vsby"],
            errors="coerce",
        )

        visibility_m = visibility_miles * METERS_PER_MILE

        for station, group in df.groupby("station"):

            if pd.isna(station):
                continue

            station = str(station)
            station_stats = get_station_stats(station)

            indices = group.index

            group_times = timestamps.loc[indices]
            group_visibility = visibility_m.loc[indices]

            valid_time = group_times.notna()

            valid_visibility = (
                group_visibility.notna()
                & (group_visibility >= 0)
                & valid_time
            )

            fog = (
                valid_visibility
                & (group_visibility <= FOG_THRESHOLD_M)
            )

            winter = group_times.dt.month.isin([11, 12, 1, 2])

            winter_valid_visibility = (
                winter & valid_visibility
            )

            winter_fog = winter & fog

            station_stats["total_observations"] += len(group)

            station_stats["valid_timestamps"] += int(
                valid_time.sum()
            )

            station_stats["valid_visibility"] += int(
                valid_visibility.sum()
            )

            station_stats["missing_visibility"] += int(
                group_visibility.isna().sum()
            )

            station_stats["invalid_visibility"] += int(
                (
                    group_visibility.notna()
                    & (group_visibility < 0)
                ).sum()
            )

            station_stats["fog_observations"] += int(fog.sum())

            station_stats["winter_observations"] += int(
                winter.sum()
            )

            station_stats["winter_valid_visibility"] += int(
                winter_valid_visibility.sum()
            )

            station_stats["winter_fog_observations"] += int(
                winter_fog.sum()
            )

            # Calendar years represented
            station_stats["years"].update(
                group_times.loc[valid_time].dt.year.unique().tolist()
            )

            # Winter season:
            # November/December belong to the following year's winter.
            winter_season = group_times.dt.year.where(
                group_times.dt.month.isin([1, 2]),
                group_times.dt.year + 1,
            )

            station_stats["winter_seasons"].update(
                winter_season.loc[winter].dropna().astype(int).unique()
            )

            station_stats["winter_fog_seasons"].update(
                winter_season.loc[winter_fog].dropna().astype(int).unique()
            )

            valid_times = group_times.loc[valid_time]

            if not valid_times.empty:

                first = valid_times.min()
                last = valid_times.max()

                if (
                    station_stats["first_observation"] is None
                    or first < station_stats["first_observation"]
                ):
                    station_stats["first_observation"] = first

                if (
                    station_stats["last_observation"] is None
                    or last > station_stats["last_observation"]
                ):
                    station_stats["last_observation"] = last

# ==================================================
# BUILD REPORT
# ==================================================

report_rows = []

for station, s in stats.items():

    metadata = station_metadata.get(station, {})

    if station in CORE_CANDIDATES:
        group = "core_candidate"
    elif station in BOUNDARY_CANDIDATES:
        group = "boundary_candidate"
    else:
        group = "outside_or_unclassified"

    valid_vis = s["valid_visibility"]
    winter_valid = s["winter_valid_visibility"]

    report_rows.append({
        "station": station,
        "station_name": metadata.get("station_name"),
        "group": group,
        "latitude": metadata.get("lat"),
        "longitude": metadata.get("lon"),
        "elevation_m": metadata.get("elev"),

        "total_observations": s["total_observations"],
        "valid_timestamps": s["valid_timestamps"],
        "valid_visibility": valid_vis,
        "missing_visibility": s["missing_visibility"],
        "invalid_visibility": s["invalid_visibility"],

        "visibility_missing_percent": (
            s["missing_visibility"] / s["total_observations"] * 100
            if s["total_observations"] else 0
        ),

        "fog_observations_le_1000m": s["fog_observations"],

        "fog_percent_of_valid_visibility": (
            s["fog_observations"] / valid_vis * 100
            if valid_vis else 0
        ),

        "winter_observations": s["winter_observations"],
        "winter_valid_visibility": winter_valid,
        "winter_fog_observations": s["winter_fog_observations"],

        "winter_fog_percent": (
            s["winter_fog_observations"] / winter_valid * 100
            if winter_valid else 0
        ),

        "years_with_data": len(s["years"]),
        "winter_seasons_with_data": len(s["winter_seasons"]),
        "winter_seasons_with_fog": len(s["winter_fog_seasons"]),

        "first_observation": s["first_observation"],
        "last_observation": s["last_observation"],
    })

report = pd.DataFrame(report_rows)

report = report.sort_values(
    ["group", "winter_fog_observations"],
    ascending=[True, False],
)

output_file = OUTPUT_DIR / "igp_station_analysis.csv"

report.to_csv(output_file, index=False)

# ==================================================
# PRINT SUMMARY
# ==================================================

print("\n" + "=" * 65)
print("STATION ANALYSIS COMPLETE")
print("=" * 65)

for group in [
    "core_candidate",
    "boundary_candidate",
    "outside_or_unclassified",
]:

    subset = report[report["group"] == group]

    print(f"\n{group.upper()}")
    print(f"Stations: {len(subset)}")
    print(
        "Valid visibility observations:",
        f"{subset['valid_visibility'].sum():,}",
    )
    print(
        "Winter fog observations:",
        f"{subset['winter_fog_observations'].sum():,}",
    )

print("\nCORE CANDIDATES - WINTER FOG COVERAGE")

columns = [
    "station",
    "station_name",
    "valid_visibility",
    "winter_valid_visibility",
    "winter_fog_observations",
    "winter_fog_percent",
    "winter_seasons_with_data",
]

print(
    report.loc[
        report["group"] == "core_candidate",
        columns,
    ].to_string(index=False)
)

print("\nREPORT SAVED TO:")
print(output_file.resolve())
