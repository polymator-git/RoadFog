"""How much of the Open-Meteo allowance the app uses, without asking Open-Meteo anything.

    python -m benchmarks.weather_quota                      # every scenario
    python -m benchmarks.weather_quota trip restart         # chosen ones
    python benchmarks/weather_quota.py --backend OLD/backend   # the same on another checkout

The real routing code runs on the built road stores, against a stand-in for the
weather service: ``httpx.AsyncClient.get`` is replaced, so nothing can leave the
machine. The stand-in charges and refuses as the service does (its source:
``ForecastApiResult.calculateQueryWeight`` and ``RateLimiter``): every place
costs ``max(1, variables / 10 * max(1, days / 14))``, up to 600 a minute, 5,000
an hour and 10,000 a day. Its weather is made up and says nothing about roads.
Its clock is simulated too, so a day takes minutes.
"""

import argparse
import asyncio
import json
import math
import os
import sys
import tempfile
import threading
import time as real_time
from datetime import datetime as real_datetime, timedelta, timezone
from types import SimpleNamespace

PLACES = {
    "delhi": (28.6315, 77.2167), "chandigarh": (30.7410, 76.7822), "ludhiana": (30.9010, 75.8573),
    "jaipur": (26.9124, 75.7873), "bikaner": (28.0229, 73.3119), "amritsar": (31.6340, 74.8723),
    "bengaluru": (12.9766, 77.5993), "mysuru": (12.3052, 76.6552), "mumbai": (18.9438, 72.8353),
    "pune": (18.5286, 73.8746), "panipat": (29.3909, 76.9635), "karnal": (29.6857, 76.9905),
}
BEGIN = real_datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc)  # 08:30 in India
TRIP_DAY = "2026-12-20"


class Clock:
    def __init__(self, begin: real_datetime = BEGIN):
        self.begin, self.ahead, self.base = begin, 0.0, real_time.monotonic()

    def now(self) -> real_datetime:
        return self.begin + timedelta(seconds=self.ahead + real_time.monotonic() - self.base)

    def pass_time(self, minutes: float) -> None:
        self.ahead += 60 * minutes

    def install(self, *modules) -> None:
        """Make ``datetime.now`` and ``time.monotonic``/``time.time`` in ``modules`` follow this clock."""
        clock = self

        class Moved(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.now().astimezone(tz) if tz else clock.now().replace(tzinfo=None)

        shim = SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")})
        shim.monotonic = lambda: real_time.monotonic() + clock.ahead
        shim.time = lambda: clock.now().timestamp()
        for module in modules:
            if hasattr(module, "datetime"):
                module.datetime = Moved
            if hasattr(module, "time"):
                module.time = shim


class Service:
    """Charges like Open-Meteo, answers with made-up weather on the IFS O1280 grid."""

    LIMITS = ((60, 600, "Minutely"), (3600, 5_000, "Hourly"), (86_400, 10_000, "Daily"))

    def __init__(self, clock: Clock):
        self.clock, self.lock = clock, threading.Lock()
        self.limited, self.delay_s = True, 0.3
        self.reset()

    def reset(self) -> None:
        self.charged: list[tuple[float, float]] = []
        self.requests = self.refused = 0
        self.calls = 0.0

    @staticmethod
    def grid(lat: float, lon: float) -> tuple[float, float]:
        n, dy = 1280, 180 / 2560.5
        best = None
        first = max(0, min(2 * n - 2, int(n - 1 - (lat - dy / 2) / dy)))
        for y in (first, first + 1):
            dx = 360 / (20 + 4 * (y if y < n else 2 * n - 1 - y))
            p = ((n - y - 1) * dy + dy / 2, round(lon / dx) * dx)
            d = (p[0] - lat) ** 2 + (p[1] - lon) ** 2
            if best is None or d < best[0]:
                best = (d, p)
        return best[1]

    async def get(self, _client, url, params=None, **_):
        import httpx
        request = httpx.Request("GET", url, params=params)
        if "latitude" not in (params or {}):  # the state of the weather model: a run takes about 7 h 40
            now = self.clock.now().timestamp()
            run = (now - 27_600) // 21_600 * 21_600
            with self.lock:
                self.requests += 1
                self.calls += 1
                self.charged.append((now, 1))
            return httpx.Response(200, json={"last_run_initialisation_time": int(run),
                                             "last_run_availability_time": int(run + 27_600)}, request=request)
        lats, lons = (str(params[k]).split(",") for k in ("latitude", "longitude"))
        names = params["hourly"].split(",")
        today = self.clock.now().date()
        if "start_date" in params:
            first, last = (real_datetime.fromisoformat(params[k]).date() for k in ("start_date", "end_date"))
        else:
            first, last = today, today + timedelta(days=int(params.get("forecast_days", 7)) - 1)
        days = (last - first).days + 1
        cost = len(lats) * max(1.0, len(names) / 10 * max(1.0, days / 14))
        with self.lock:
            self.requests += 1
            now = self.clock.now().timestamp()
            for window, limit, name in self.LIMITS if self.limited else ():
                if sum(c for t, c in self.charged if t // window == now // window) >= limit:
                    self.refused += 1
                    return httpx.Response(429, json={"error": True, "reason": f"{name} API request limit exceeded."},
                                          request=request)
            self.charged.append((now, cost))
            self.calls += cost
        await asyncio.sleep(self.delay_s)
        hours = [real_datetime(first.year, first.month, first.day) + timedelta(hours=h) for h in range(24 * days)]
        stamps = [h.strftime("%Y-%m-%dT%H:%M") for h in hours]
        answers = []
        for lat, lon in zip(map(float, lats), map(float, lons)):
            a, b = self.grid(lat, lon)
            values = {"temperature_2m": [12.0] * len(hours), "dew_point_2m": [11.0] * len(hours),
                      "relative_humidity_2m": [93.0] * len(hours), "cloud_cover": [40.0] * len(hours),
                      "visibility": [round(300 + 9_000 * abs(math.sin(7 * a + 5 * b + h.hour / 4)), -1) for h in hours]}
            answers.append({"latitude": a, "longitude": b, "hourly_units": {},
                            "hourly": {"time": stamps, **{n: values.get(n, [1.0] * len(hours)) for n in names}}})
        return httpx.Response(200, json=answers if len(answers) > 1 else answers[0], request=request)


class App:
    """The server's own functions, called as the web app's requests would."""

    def __init__(self, clock: Clock, service: Service):
        import httpx
        httpx.AsyncClient.get = lambda client, url, **kw: service.get(client, url, **kw)
        from pathfinding import api, environment, forecast_field
        from services import weather_api
        self.api, self.environment, self.forecast_field, self.weather_api = api, environment, forecast_field, weather_api
        self.clock, self.service = clock, service
        modules = [environment, weather_api]
        for name in ("weather_store", "weather_runs", "weather_quota"):
            if os.path.exists(os.path.join(os.path.dirname(weather_api.__file__), f"{name}.py")):
                modules.append(__import__(f"services.{name}", fromlist=[name]))
        clock.install(*modules)
        self.engine = api.default_engine()
        self.start()

    def start(self) -> None:
        """What a new server process begins with: nothing in memory."""
        getattr(self.weather_api, "_FORECAST_CACHE", {}).clear()
        getattr(self.weather_api, "reset", lambda: None)()
        self.engine.cache.clear()
        self.environment.register_open_meteo()

    def search(self, trip: str, *, day: str = TRIP_DAY, hour: int = 14, window_h: float = 3.0, others: int = 2) -> dict:
        ends = [dict(zip(("lat", "lon"), PLACES[name])) for name in trip.split("-")]
        leave = real_datetime.fromisoformat(f"{day}T{hour:02}:00:00+05:30")
        window = {"departure_step_minutes": 30, "departure_refine_minutes": 30} if window_h else {}
        return self.api.optimize(self.api.OptimizeRouteRequest(
            origin=ends[0], destination=ends[1], departure_time=leave,
            latest_departure=leave + timedelta(hours=window_h) if window_h else None,
            preferences={"time_weight": 1, "distance_weight": 0, "exposure_weight": 1, "max_extra_ratio": None,
                         "max_extra_minutes": 45, "wait_weight": 0.4},
            options={"alternatives": others, "max_routes": others + 1, "time_budget_s": 50, "time_resolution_s": 600, **window}),
            self.engine)

    def map_layers(self, answer: dict) -> dict:
        """The area the web app shows around an answer's routes."""
        lines = [p for r in answer["routes"] for p in r["geometry"]]
        down, up = (lambda x: math.floor((x - 0.8) * 4) / 4), (lambda x: math.ceil((x + 0.8) * 4) / 4)
        bounds = (down(min(p[0] for p in lines)), down(min(p[1] for p in lines)),
                  up(max(p[0] for p in lines)), up(max(p[1] for p in lines)))
        times = [real_datetime.fromisoformat(r[k]) for r in answer["routes"] for k in ("departure", "arrival")]
        first = min(times).replace(minute=0, second=0)
        return self.forecast_field.field(self.forecast_field._source, bounds, first, max(times))


def scenarios(app: App):
    """Each yields ``(what happened, action)``; an action returns something to remark on."""
    def coverage(answer):
        return f"forecast {answer['coverage']['forecast']['status']}"

    def trip(name, **kw):
        def act():
            app.last = app.search(name, **kw)
            return coverage(app.last)
        return act

    def layers():
        out = app.map_layers(app.last)
        return f"{out['status']}, {out['fog_coverage']:.0%} of {out['grid']['rows'] * out['grid']['columns']} squares"

    def later(minutes, act):
        def run():
            app.clock.pass_time(minutes)
            return act()
        return run

    def restarted(act):
        def run():
            app.start()
            return act()
        return run

    def together(name, people):
        def run():
            out = []
            threads = [threading.Thread(target=lambda: out.append(coverage(app.search(name)))) for _ in range(people)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            return ", ".join(sorted(set(out)))
        return run

    dc = "delhi-chandigarh"
    quick = {"others": 0, "window_h": 0}  # the same roads, so the same calls, without the long searches
    return {
        "trip": [("first search, Delhi-Chandigarh", trip(dc)), ("its map layers", layers),
                 ("one other departure time", trip(dc, hour=16, window_h=0)), ("its map layers", layers),
                 ("same trip 35 minutes later", later(35, trip(dc))), ("its map layers", layers),
                 ("asked now, leaving two days later", trip(dc, day="2026-12-22")),
                 ("the way back", trip("chandigarh-delhi"))],
        "refresh": [("search, tomorrow's trip", trip(dc, **quick)),
                    ("searched again 1 h later", later(60, trip(dc, **quick))),
                    ("again after the next model run (6 h)", later(300, trip(dc, **quick))),
                    ("again two days after the first", later(42 * 60, trip(dc, day="2026-12-22", **quick)))],
        "restart": [("search", trip(dc)), ("server restarted, same search", restarted(trip(dc))),
                    ("restarted again", restarted(trip(dc)))],
        "together": [("four people, the same new trip at once", together(dc, 4))],
        "corridors": [(name, later(2, trip(name, **quick))) for name in
                      ("panipat-karnal", "bengaluru-mysuru", "mumbai-pune", dc, "delhi-ludhiana",
                       "bikaner-amritsar", "delhi-jaipur", "delhi-bengaluru")]
        + [("map layers, Delhi-Bengaluru", layers)],
        "prototype": [("/api/fog-map", lambda: asyncio.run(app.weather_api.fetch_weather()) and "6 cities"),
                      ("/api/fog-map again", lambda: asyncio.run(app.weather_api.fetch_weather()) and "6 cities")],
        "day": [(f"{8.5 + k * 0.75:.2f} h: {name}", later(45, trip(name, **quick)) if k else trip(name, **quick)) for k, name in
                enumerate([dc, "delhi-ludhiana", dc, "mumbai-pune", dc, "delhi-jaipur", "bengaluru-mysuru", dc,
                           "delhi-ludhiana", "mumbai-pune", dc, "delhi-jaipur", dc, "bengaluru-mysuru", dc, "mumbai-pune"])],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("scenarios", nargs="*", metavar="SCENARIO")
    parser.add_argument("--backend", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--json", action="store_true", help="one JSON object per step instead of a table")
    parser.add_argument("--limits", action="store_true", help="also refuse as the service does")
    args = parser.parse_args(argv)
    os.chdir(args.backend)
    sys.path.insert(0, args.backend)
    os.environ["FOGROUTE_DEFAULT_EXPOSURE_MODEL"] = "open_meteo"
    for name in args.scenarios or list(scenarios(SimpleNamespace())):
        with tempfile.TemporaryDirectory() as cache:  # never the real forecast cache or call ledger
            os.environ["FOGROUTE_WEATHER_DB"] = os.path.join(cache, "weather.sqlite")
            clock = Clock()
            service = Service(clock)
            service.limited = args.limits
            app = App(clock, service)
            total = 0.0
            for what, act in scenarios(app)[name]:
                service.reset() if not args.limits else None
                before, requests = service.calls, service.requests
                began = real_time.perf_counter()
                says = act()
                calls = service.calls - before
                total += calls
                row = {"scenario": name, "step": what, "calls": round(calls, 1), "requests": service.requests - requests,
                       "seconds": round(real_time.perf_counter() - began, 2), "says": says}
                print(json.dumps(row) if args.json else
                      f"{name:10} {what:42} {row['calls']:7g} calls {row['requests']:3} requests  {says}", flush=True)
            if not args.json:
                print(f"{name:10} {'TOTAL':42} {total:7g} calls\n", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
