
import time
from pathlib import Path

import pandas as pd
import requests


BASE_URL = (
    "https://mesonet.agron.iastate.edu/"
    "cgi-bin/request/asos.py"
)

STATION_FILE = Path("data/raw/north_india_stations.csv")
OUTPUT_DIR = Path("data/raw/iem_metar")

START_YEAR = 2000
END_YEAR = 2027  # Exclusive: includes all of 2026

CHUNK_YEARS = 5
REQUEST_DELAY = 1.2
MAX_RETRIES = 5

REQUIRED_COLUMNS = {
    "station",
    "valid",
    "vsby",
    "tmpf",
    "dwpf",
    "relh",
}


def load_stations():
    stations = pd.read_csv(STATION_FILE)

    stations["begints"] = pd.to_datetime(
        stations["begints"],
        errors="coerce",
        utc=True,
    )

    stations["endts"] = pd.to_datetime(
        stations["endts"],
        errors="coerce",
        utc=True,
    )

    # Exclude stations without known archive start dates.
    # We will investigate these separately.
    unknown = stations[stations["begints"].isna()]

    if len(unknown):
        print("\nStations with unknown archive start dates:")
        print(unknown["stid"].tolist())

    stations = stations.dropna(subset=["begints"])

    return stations.drop_duplicates(subset=["stid"])


def download_chunk(stations, start_year, end_year):
    output_file = OUTPUT_DIR / (
        f"METAR_{start_year}_{end_year - 1}.csv"
    )

    if output_file.exists() and output_file.stat().st_size > 100:
        print(f"Already exists, skipping: {output_file.name}")
        return

    params = [
        ("data", "all"),
        ("year1", str(start_year)),
        ("month1", "1"),
        ("day1", "1"),
        ("year2", str(end_year)),
        ("month2", "1"),
        ("day2", "1"),
        ("tz", "Etc/UTC"),
        ("format", "onlycomma"),
        ("latlon", "yes"),
        ("elev", "yes"),
        ("missing", "empty"),
        ("trace", "empty"),
        ("direct", "no"),
        ("report_type", "3"),
        ("report_type", "4"),
    ]

    for station in stations["stid"].astype(str):
        params.append(("station", station))

    for attempt in range(MAX_RETRIES):
        try:
            response = requests.get(
                BASE_URL,
                params=params,
                timeout=300,
            )

            if response.status_code in (429, 503):
                wait = 15 * (attempt + 1)
                print(f"Server busy. Waiting {wait}s...")
                time.sleep(wait)
                continue

            response.raise_for_status()

            from io import StringIO

            df = pd.read_csv(StringIO(response.text))

            if not REQUIRED_COLUMNS.issubset(df.columns):
                print(
                    f"Unexpected response for {start_year}-{end_year - 1}"
                )
                print(df.columns.tolist())
                return

            if df.empty:
                print(
                    f"No observations: {start_year}-{end_year - 1}"
                )
                # Save an empty but valid CSV with headers.
                df.to_csv(output_file, index=False)
                return

            df.to_csv(output_file, index=False)

            print(
                f"Downloaded {start_year}-{end_year - 1}: "
                f"{len(df):,} observations | "
                f"{len(stations)} stations | "
                f"{output_file.stat().st_size / 1e6:.2f} MB"
            )

            return

        except (requests.RequestException, pd.errors.ParserError) as error:
            wait = 15 * (attempt + 1)
            print(f"Error: {error}")
            time.sleep(wait)

    print(f"FAILED: {start_year}-{end_year - 1}")


def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    stations = load_stations()

    print("=" * 55)
    print("FOGROUTE - HISTORICAL METAR DATA DOWNLOAD")
    print("=" * 55)
    print(f"Stations eligible: {len(stations)}")
    print(f"Period: {START_YEAR} to {END_YEAR - 1}")
    print(f"Output: {OUTPUT_DIR}")
    print("=" * 55)

    for start_year in range(
        START_YEAR,
        END_YEAR,
        CHUNK_YEARS,
    ):
        end_year = min(
            start_year + CHUNK_YEARS,
            END_YEAR,
        )

        chunk_start = pd.Timestamp(
            f"{start_year}-01-01",
            tz="UTC",
        )

        chunk_end = pd.Timestamp(
            f"{end_year}-01-01",
            tz="UTC",
        )

        active = stations[
            (stations["begints"] < chunk_end)
            & (
                stations["endts"].isna()
                | (stations["endts"] >= chunk_start)
            )
        ]

        if active.empty:
            print(f"No active stations: {start_year}-{end_year - 1}")
            continue

        print(
            f"\nRequesting {start_year}-{end_year - 1} "
            f"for {len(active)} stations..."
        )

        download_chunk(
            active,
            start_year,
            end_year,
        )

        time.sleep(REQUEST_DELAY)

    print("\nDownload process finished.")
    print("Check the output directory for any missing chunks.")


if __name__ == "__main__":
    main()
