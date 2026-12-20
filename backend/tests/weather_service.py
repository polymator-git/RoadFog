"""A stand-in for Open-Meteo in tests: answers with recorded forecasts, charges and refuses as it does."""

import asyncio
import json
import threading
import time as real_time
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx

from services import weather_api, weather_quota, weather_runs, weather_store

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "open_meteo_2026-12-19.json").read_text())
ANSWERS = {tuple(a["asked"]): a for a in FIXTURE["answers"]}
HILL = tuple(FIXTURE["hill"])
SHARED = [tuple(p) for p in FIXTURE["shared_point"]]  # two places on one point of the model's grid
PLACES = [p for p in ANSWERS if p != HILL and p not in SHARED]
RECORDED = datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc)


class Clock:
    """``time.time`` of the weather modules; real waiting still passes."""

    def __init__(self, monkeypatch, start=RECORDED):
        self.offset = start.timestamp() - real_time.time()
        shim = SimpleNamespace(**{k: getattr(real_time, k) for k in dir(real_time) if not k.startswith("_")})
        shim.time = self.now
        for module in (weather_api, weather_quota, weather_runs, weather_store):
            monkeypatch.setattr(module, "time", shim)

    def now(self) -> float:
        return real_time.time() + self.offset

    def pass_time(self, seconds: float) -> None:
        self.offset += seconds


class Service:
    """Put in place of ``httpx.AsyncClient``."""

    def __init__(self, monkeypatch, clock):
        self.clock, self.requests, self.places = clock, [], []
        self.status, self.reason, self.error, self.delay, self.headers = 200, "", None, 0.0, {}
        self.meta, self.change = None, None  # ``change(values)`` stands for a newer model run
        self.at_once = self.most_at_once = 0
        self.lock = threading.Lock()
        monkeypatch.setattr(weather_api.httpx, "AsyncClient", lambda **options: self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None):
        request = httpx.Request("GET", url)
        if url == weather_runs.META_URL:
            return httpx.Response(200 if self.meta else 500, json=self.meta or {}, request=request)
        places = list(zip(map(float, params["latitude"].split(",")), map(float, params["longitude"].split(","))))
        with self.lock:
            self.requests.append(params)
            self.places += places
            self.at_once += 1
            self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            await asyncio.sleep(self.delay)
        finally:
            with self.lock:
                self.at_once -= 1
        if self.error is not None:
            raise self.error
        if self.status != 200:
            return httpx.Response(self.status, json={"error": True, "reason": self.reason}, request=request)
        answers = [self.answer(p, params) for p in places]
        return httpx.Response(200, json=answers if len(answers) > 1 else answers[0], headers=self.headers, request=request)

    def answer(self, place, params) -> dict:
        known = ANSWERS.get(place)
        if known is None:  # somewhere never recorded: a place without values, not invented ones
            return {"latitude": place[0], "longitude": place[1], "hourly": {
                "time": [params["start_date"] + "T00:00"],
                **{v: [None] for v in params["hourly"].split(",")}}}
        hourly = known["hourly"]
        first, last = date.fromisoformat(params["start_date"]), date.fromisoformat(params["end_date"])
        rows = [i for i, t in enumerate(hourly["time"]) if first <= date.fromisoformat(t[:10]) <= last]
        out = {n: [hourly[n][i] for i in rows] for n in ("time", *params["hourly"].split(","))}
        if self.change:
            out["visibility"] = [self.change(v) for v in out["visibility"]]
        return {"latitude": known["latitude"], "longitude": known["longitude"], "hourly": out}


def points(places) -> list[dict]:
    return [{"lat": a, "lon": b} for a, b in places]
