"""Manual METAR download smoke test.

This is intentionally opt-in: importing test modules must never perform a
network request or write raw data. Run it directly with
``FOGROUTE_RUN_LIVE_METAR=1`` when network access is available.
"""

import os
from io import StringIO
from pathlib import Path


def download_vidp():
    import pandas as pd
    import requests

    url = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
    params = [
        ("station", "VIDP"), ("data", "all"), ("year1", "2025"),
        ("month1", "12"), ("day1", "1"), ("year2", "2025"),
        ("month2", "12"), ("day2", "8"), ("tz", "Etc/UTC"),
        ("format", "onlycomma"), ("latlon", "yes"), ("elev", "yes"),
        ("missing", "empty"), ("trace", "empty"), ("direct", "no"),
        ("report_type", "3"), ("report_type", "4"),
    ]
    response = requests.get(url, params=params, timeout=120)
    response.raise_for_status()
    return pd.read_csv(StringIO(response.text))


if __name__ == "__main__":
    if os.environ.get("FOGROUTE_RUN_LIVE_METAR") != "1":
        raise SystemExit("Set FOGROUTE_RUN_LIVE_METAR=1 to run the live download")
    frame = download_vidp()
    output = Path("data/raw/iem_metar/VIDP_test_dec_2025.csv")
    output.parent.mkdir(parents=True, exist_ok=True)
    frame.to_csv(output, index=False)
    print(f"Downloaded {len(frame)} observations to {output}")
