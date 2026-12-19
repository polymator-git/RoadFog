"""Time a whole search as the app asks for it, stage by stage, on built stores.

    python -m benchmarks.fresh_search                      # the regression set
    python -m benchmarks.fresh_search bengaluru-mysuru     # chosen cases
    python -m benchmarks.fresh_search --cold delhi-ludhiana

Every case runs twice in one process: first as a corridor the running server
has not seen (roads from the store, forecast from the service), then repeated
(both in memory). ``--cold`` drops the store's cached pages before each first
run. On file systems that go through a block device of their own (NTFS over
FUSE) that is not enough: drop everything first, which needs root, with
``sync; echo 3 > /proc/sys/vm/drop_caches``.

The forecast comes from the stand-in of ``weather_quota``, with made-up weather, and
nothing leaves the machine. ``--live`` asks the real service instead: hundreds of
calls per new corridor, booked on the app's own budget, with a pause between cases
because the free service allows 600 a minute.

Stages, in seconds: ``roads`` (disk, decoding, graph), ``forecast`` (what is
left of the download once the roads are there), ``first`` (until the fastest route
is known), ``departures``, ``alternatives``, ``total`` (what the app waits for).
"""

import argparse
import os
import resource
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

import httpx

from benchmarks.weather_quota import Clock, Service
from pathfinding import api, environment

PLACES = {
    "delhi": (28.6315, 77.2167), "chandigarh": (30.7410, 76.7822), "ludhiana": (30.9010, 75.8573),
    "jaipur": (26.9124, 75.7873), "hisar": (29.1492, 75.7217), "bikaner": (28.0229, 73.3119),
    "amritsar": (31.6340, 74.8723), "bengaluru": (12.9766, 77.5993), "mysuru": (12.3052, 76.6552),
    "mumbai": (18.9438, 72.8353), "pune": (18.5286, 73.8746), "portblair": (11.6683, 92.7378),
}
# The demonstration corridor, the one reported slow, and one nothing was ever tuned on.
REGRESSION_SET = ("delhi-chandigarh", "delhi-ludhiana", "bikaner-amritsar")


def app_request(case: str, window_h: float = 3.0, detour_min: float = 45.0) -> api.OptimizeRouteRequest:
    """What the web app sends for a trip tomorrow at 14:00 with a flexible departure."""
    ends = [dict(zip(("lat", "lon"), PLACES[name])) for name in case.split("-")]
    start = (datetime.now().astimezone() + timedelta(days=1)).replace(hour=14, minute=0, second=0, microsecond=0)
    return api.OptimizeRouteRequest(
        origin=ends[0], destination=ends[1], departure_time=start,
        latest_departure=start + timedelta(hours=window_h) if window_h else None,
        preferences={"time_weight": 1, "distance_weight": 0, "exposure_weight": 1, "max_extra_ratio": None,
                     "max_extra_minutes": detour_min, "wait_weight": 0.4},
        options={"alternatives": 2, "max_routes": 3, "time_budget_s": 50, "time_resolution_s": 600,
                 "departure_step_minutes": 30, "departure_refine_minutes": 30})


def drop_cached_pages(engine) -> None:
    for region in engine.registry.available():
        handle = os.open(engine.registry.layout.store(region), os.O_RDONLY)
        try:
            os.posix_fadvise(handle, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(handle)


def pretend() -> None:
    """Replace the weather service, and keep the real forecast store and its record of calls out of it."""
    os.environ["FOGROUTE_WEATHER_DB"] = os.path.join(tempfile.mkdtemp(prefix="fogroute-"), "weather.sqlite")
    service = Service(Clock(datetime.now(timezone.utc)))
    service.limited = False
    httpx.AsyncClient.get = lambda client, url, **options: service.get(client, url, **options)


def run(engine, case: str) -> tuple[str, dict]:
    began = time.perf_counter()
    answer = api.optimize(app_request(case), engine)
    total, t = time.perf_counter() - began, answer["timings"]
    row = {"roads": answer["graph"].get("load_s"), "forecast": t.get("forecast_s"), "first": t.get("first_route_s"),
           "departures": t.get("departure_s"), "alternatives": t.get("alternatives_s"), "total": round(total, 2),
           "edges": answer["graph"].get("edges")}
    routes = "; ".join(f"{r['drive_s'] / 60:.0f} min {r['length_m'] / 1000:.0f} km" for r in answer["routes"])
    cover = answer["coverage"]
    return f"{answer['status']}, forecast {cover['forecast']['status']} [{routes}]", row


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*", default=REGRESSION_SET, metavar="FROM-TO")
    parser.add_argument("--cold", action="store_true")
    parser.add_argument("--live", action="store_true", help="spend real Open-Meteo calls")
    parser.add_argument("--pause", type=float, default=15.0, help="seconds between cases with --live")
    args = parser.parse_args(argv)
    if not args.live:
        pretend()
    environment.register_open_meteo()
    engine = api.default_engine()
    engine.registry.select(*(api.Point(lat=a, lon=b).coordinate() for a, b in
                             (PLACES[p] for p in args.cases[0].split("-"))))  # opened, as on a running server
    for number, case in enumerate(args.cases):
        if number and args.live:
            time.sleep(args.pause)
        if args.cold:
            drop_cached_pages(engine)
        for label in ("cold" if args.cold else "new", "repeat"):
            says, row = run(engine, case)
            print(f"{case:20} {label:7}" + "  ".join(f"{k} {v}" for k, v in row.items() if v is not None), flush=True)
        print(f"{'':20} {says}", flush=True)
    print(f"peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6:.2f} GB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
