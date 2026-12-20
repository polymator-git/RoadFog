"""Open-Meteo calls for many different journeys all over India, without asking Open-Meteo anything.

    python -m benchmarks.nationwide_quota                         # 10, 50 and 100 journeys
    python benchmarks/nationwide_quota.py --backend OLD/backend    # the same on another checkout

First the real routing code reads each journey's roads from the built store and says which
places it wants a forecast for (``--workers`` processes; it stops before searching for
routes, which needs no weather). Then those wishes go one after the other, spread over ten
hours of one day, through the backend's real forecast cache to the stand-in service
of ``weather_quota``: once without any limits, to count what is wanted, and once
with the app's and the service's limits, to count who gets a forecast.

Journeys are drawn with a fixed seed: 40 in 100 under 250 km, 40 up to 700 km, 20
longer. The first 10 and 50 of the hundred make the smaller sets.
"""

import argparse
import json
import math
import os
import random
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from weather_quota import TRIP_DAY, Clock, Service  # noqa: E402

CITIES = {
    "Delhi": (28.6315, 77.2167), "Chandigarh": (30.7410, 76.7822), "Ludhiana": (30.9010, 75.8573),
    "Amritsar": (31.6340, 74.8723), "Jammu": (32.7266, 74.8570), "Srinagar": (34.0837, 74.7973),
    "Shimla": (31.1048, 77.1734), "Dehradun": (30.3165, 78.0322), "Jaipur": (26.9124, 75.7873),
    "Jodhpur": (26.2389, 73.0243), "Udaipur": (24.5854, 73.7125), "Bikaner": (28.0229, 73.3119),
    "Kota": (25.2138, 75.8648), "Agra": (27.1767, 78.0081), "Lucknow": (26.8467, 80.9462),
    "Kanpur": (26.4499, 80.3319), "Varanasi": (25.3176, 82.9739), "Prayagraj": (25.4358, 81.8463),
    "Gorakhpur": (26.7606, 83.3732), "Patna": (25.5941, 85.1376), "Gaya": (24.7914, 85.0002),
    "Ranchi": (23.3441, 85.3096), "Jamshedpur": (22.8046, 86.2029), "Kolkata": (22.5726, 88.3639),
    "Asansol": (23.6739, 86.9524), "Siliguri": (26.7271, 88.3953), "Guwahati": (26.1445, 91.7362),
    "Shillong": (25.5788, 91.8933), "Silchar": (24.8333, 92.7789), "Bhubaneswar": (20.2961, 85.8245),
    "Sambalpur": (21.4669, 83.9812), "Raipur": (21.2514, 81.6296), "Nagpur": (21.1458, 79.0882),
    "Bhopal": (23.2599, 77.4126), "Indore": (22.7196, 75.8577), "Jabalpur": (23.1815, 79.9864),
    "Gwalior": (26.2183, 78.1828), "Ahmedabad": (23.0225, 72.5714), "Surat": (21.1702, 72.8311),
    "Vadodara": (22.3072, 73.1812), "Rajkot": (22.3039, 70.8022), "Mumbai": (18.9438, 72.8353),
    "Pune": (18.5286, 73.8746), "Nashik": (19.9975, 73.7898), "Aurangabad": (19.8762, 75.3433),
    "Solapur": (17.6599, 75.9064), "Kolhapur": (16.7050, 74.2433), "Panaji": (15.4909, 73.8278),
    "Hubballi": (15.3647, 75.1240), "Bengaluru": (12.9766, 77.5993), "Mysuru": (12.3052, 76.6552),
    "Mangaluru": (12.9141, 74.8560), "Hyderabad": (17.3850, 78.4867), "Warangal": (17.9689, 79.5941),
    "Vijayawada": (16.5062, 80.6480), "Visakhapatnam": (17.6868, 83.2185), "Tirupati": (13.6288, 79.4192),
    "Chennai": (13.0827, 80.2707), "Coimbatore": (11.0168, 76.9558), "Madurai": (9.9252, 78.1198),
    "Tiruchirappalli": (10.7905, 78.7047), "Kochi": (9.9312, 76.2673), "Thiruvananthapuram": (8.5241, 76.9366),
}
SIZES = (10, 50, 100)
DAY_S = 10 * 3600


def kilometres(a: str, b: str) -> float:
    (p, q), (r, s) = CITIES[a], CITIES[b]
    return 111.2 * math.hypot(p - r, (q - s) * math.cos(math.radians((p + r) / 2)))


def journeys() -> list[tuple[str, str]]:
    """Hundred different pairs, in an order that mixes lengths."""
    rng, out = random.Random(2026), []
    ranges = [(40, 250)] * 4 + [(250, 700)] * 4 + [(700, 2500)] * 2
    while len(out) < max(SIZES):
        bounds = ranges[:]
        rng.shuffle(bounds)
        for low, high in bounds:
            while True:
                a, b = rng.sample(sorted(CITIES), 2)
                if low <= kilometres(a, b) < high and (a, b) not in out and (b, a) not in out:
                    out.append((a, b))
                    break
    return out


class Enough(Exception):
    """The roads have said which places they need."""


def record(part: int, parts: int, path: str) -> None:
    """Write which places every ``parts``-th journey asks a forecast for: [guessed early, needed]."""
    from pathfinding import api, environment
    wishes: list = []

    def prefetch(self, points, start, end, **_):
        wishes.append((threading.current_thread().name, [(p.lat, p.lon) for p in points], start.isoformat(), end.isoformat()))
        if threading.current_thread().name != "fogroute-forecast":
            raise Enough

    environment.OpenMeteoPredictionProvider.prefetch = prefetch
    environment.register_open_meteo()
    engine = api.default_engine()
    leave = datetime.fromisoformat(f"{TRIP_DAY}T14:00:00+05:30")
    out = {}
    for k, (a, b) in enumerate(journeys()):
        if k % parts != part:
            continue
        wishes.clear()
        engine.cache.clear()
        ends = [dict(zip(("lat", "lon"), CITIES[name])) for name in (a, b)]
        try:
            answer = api.optimize(api.OptimizeRouteRequest(
                origin=ends[0], destination=ends[1], departure_time=leave, latest_departure=leave + timedelta(hours=3),
                options={"time_budget_s": 60}), engine)
            problem = answer["status"]
        except Enough:
            problem = None
        for thread in threading.enumerate():
            if thread.name == "fogroute-forecast":
                thread.join()
        out[k] = {"problem": problem, "wishes": sorted((w for w in wishes), key=lambda w: w[0] != "fogroute-forecast")}
        print(f"{a}-{b}: {problem or str(len(wishes[-1][1])) + ' places'}", file=sys.stderr, flush=True)
    with open(path, "w") as f:
        json.dump(out, f)


def replay(wishes: dict, size: int, limited: bool, with_map: bool = False) -> dict:
    import httpx
    from pathfinding import environment, forecast_field
    from pathfinding.schemas import Coordinate
    from services import weather_api
    with tempfile.TemporaryDirectory() as folder:
        os.environ["FOGROUTE_WEATHER_DB"] = os.path.join(folder, "weather.sqlite")
        for name in ("DAY", "HOUR", "MINUTE"):
            os.environ[f"FOGROUTE_WEATHER_CALLS_PER_{name}"] = "" if limited else "1000000"
        clock = Clock()
        service = Service(clock)
        service.limited, service.delay_s = limited, 0.0
        httpx.AsyncClient.get = lambda client, url, **options: service.get(client, url, **options)
        modules = [environment, weather_api]
        for name in ("weather_store", "weather_runs", "weather_quota"):
            if os.path.exists(os.path.join(os.path.dirname(weather_api.__file__), f"{name}.py")):
                modules.append(__import__(f"services.{name}", fromlist=[name]))
        clock.install(*modules)
        getattr(weather_api, "_FORECAST_CACHE", {}).clear()
        getattr(weather_api, "reset", lambda: None)()
        provider = environment.register_open_meteo()
        full = partly = none = 0
        for k, (a, b) in enumerate(journeys()[:size]):
            if k:
                clock.pass_time(DAY_S / size / 60)
            mine = wishes[str(k)]
            if mine["problem"]:
                continue
            for _, places, start, end in mine["wishes"]:
                points = [Coordinate(*p) for p in places]
                period = datetime.fromisoformat(start), datetime.fromisoformat(end)
                provider.prefetch(points, *period)
            missing = provider.freshness(points, *period)["missing_share"]
            full, partly, none = full + (missing == 0), partly + (0 < missing < 1), none + (missing == 1)
            if with_map:
                (p, q), (r, s) = CITIES[a], CITIES[b]
                down, up = (lambda x: math.floor((x - 0.8) * 4) / 4), (lambda x: math.ceil((x + 0.8) * 4) / 4)
                leave = datetime.fromisoformat(f"{TRIP_DAY}T14:00:00+05:30")
                forecast_field.field(forecast_field._source, (down(min(p, r)), down(min(q, s)), up(max(p, r)), up(max(q, s))),
                                     leave, leave + timedelta(hours=min(46, math.ceil(kilometres(a, b) / 45))))
        out = {"journeys": size, "limits": limited, "map layers": with_map, "calls": round(service.calls),
               "refused": service.refused, "full": full, "partial": partly, "none": none}
        getattr(weather_api, "reset", lambda: None)()
        return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backend", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--workers", type=int, default=4, help="processes reading roads, about 1 GB of memory each")
    parser.add_argument("--wishes", help="keep the recorded places in this file, and use it if it exists")
    parser.add_argument("--record", nargs=3, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    os.chdir(args.backend)
    sys.path.insert(0, args.backend)
    os.environ["FOGROUTE_DEFAULT_EXPOSURE_MODEL"] = "open_meteo"
    if args.record:
        record(int(args.record[0]), int(args.record[1]), args.record[2])
        return 0
    if args.wishes and os.path.exists(args.wishes):
        with open(args.wishes) as f:
            wishes = json.load(f)
    else:
        with tempfile.TemporaryDirectory() as folder:
            parts = [os.path.join(folder, f"{k}.json") for k in range(args.workers)]
            jobs = [subprocess.Popen([sys.executable, os.path.abspath(__file__), "--backend", args.backend,
                                      "--record", str(k), str(args.workers), part]) for k, part in enumerate(parts)]
            if any([job.wait() for job in jobs]):
                return 1
            wishes = {}
            for part in parts:
                with open(part) as f:
                    wishes |= json.load(f)
        if args.wishes:
            with open(args.wishes, "w") as f:
                json.dump(wishes, f)
    lost = [f"{a}-{b}: {wishes[str(k)]['problem']}" for k, (a, b) in enumerate(journeys()) if wishes[str(k)]["problem"]]
    print("without a route, so without a forecast:", ", ".join(lost) or "none")
    for size in SIZES:
        for options in ({"limited": False}, {"limited": False, "with_map": True}, {"limited": True, "with_map": True}):
            print(json.dumps(replay(wishes, size, **options)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
