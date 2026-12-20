
import pandas as pd
from pathlib import Path

IEM_STATION_URL = (
    "https://mesonet.agron.iastate.edu/"
    "sites/networks.php?format=csv&nohtml=&special=allasos"
)

NORTH_INDIA = {
    "min_lat": 23.0,
    "max_lat": 35.5,
    "min_lon": 69.0,
    "max_lon": 89.5,
}


def build_station_inventory():
    print("Downloading global IEM station inventory...")

    stations = pd.read_csv(IEM_STATION_URL)

    # Keep only India's ASOS/METAR network.
    india = stations[
        stations["iem_network"] == "IN__ASOS"
    ].copy()

    # Restrict to our broad North India collection region.
    north = india[
        india["lat"].between(
            NORTH_INDIA["min_lat"],
            NORTH_INDIA["max_lat"],
        )
        & india["lon"].between(
            NORTH_INDIA["min_lon"],
            NORTH_INDIA["max_lon"],
        )
    ].copy()

    north["begints"] = pd.to_datetime(
        north["begints"], errors="coerce", utc=True
    )
    north["endts"] = pd.to_datetime(
        north["endts"], errors="coerce", utc=True
    )

    north = north.drop_duplicates(subset=["stid"])
    north = north.sort_values("stid")

    output_dir = Path("data/raw")
    output_dir.mkdir(parents=True, exist_ok=True)

    output_path = output_dir / "north_india_stations.csv"
    north.to_csv(output_path, index=False)

    print("\nStation inventory generated successfully.")
    print(f"Indian stations: {len(india)}")
    print(f"North India stations: {len(north)}")
    print(f"Saved to: {output_path}")

    print("\nAvailable North Indian stations:")
    print(
        north[
            [
                "stid",
                "station_name",
                "lat",
                "lon",
                "elev",
                "begints",
                "endts",
            ]
        ].to_string(index=False)
    )


if __name__ == "__main__":
    build_station_inventory()
