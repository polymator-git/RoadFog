"""Weather forecasts from Open-Meteo: the only door to that service.

Everything that needs a forecast (routes, departure times, fog scores, map
layers, the corridor prototype) comes through here, so everything shares one
store on disk (``weather_store``), one budget (``weather_quota``) and one idea of
when a forecast is out of date (``weather_runs``).

``fetch_forecast_for_coordinates`` turns coordinates into points of the weather
model's own grid, reads what is stored, and downloads only points that are missing
or belong to an older model run. Points somebody else is downloading already are
waited for, in this process or another. What is paid for is kept: a download goes
on, and is stored, if the request that started it is cancelled meanwhile.

If the budget is used up or the service is down, nothing is made up. A stored
forecast of an earlier run still serves for ``MAX_STALE_S``, marked ``stale``;
other places are left out; ``problem`` says why.
"""

import asyncio
import logging
import math
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

import httpx
import numpy as np

from . import weather_runs, weather_store
from .forecast_grid import GridPoint
from .weather_quota import QuotaExhausted, QuotaManager, cost_of, purpose, spending_for
from .weather_store import VARIABLES, StoredForecast, WeatherStore

log = logging.getLogger(__name__)

BASE_URL = "https://api.open-meteo.com/v1/forecast"

# Initial sample locations along the Delhi-Chandigarh corridor
LOCATIONS = [
    {"name": "Delhi", "latitude": 28.6139, "longitude": 77.2090},
    {"name": "Sonipat", "latitude": 28.9931, "longitude": 77.0151},
    {"name": "Panipat", "latitude": 29.3909, "longitude": 76.9635},
    {"name": "Karnal", "latitude": 29.6857, "longitude": 76.9905},
    {"name": "Ambala", "latitude": 30.3782, "longitude": 76.7767},
    {"name": "Chandigarh", "latitude": 30.7333, "longitude": 76.7794},
]

FORECAST_DAYS = 16        # how far ahead Open-Meteo forecasts
USUAL_DAYS = 8            # asked for every time: a place costs the same for 1 day or 15
POINTS_PER_REQUEST = 100  # several at once come back sooner than one large one
MAX_REQUESTS = 4          # at once; the service queues five per address and refuses more
ATTEMPTS = 3
DOWNLOAD_S = 30.0         # for one download with its retries; less than a claim lasts
MAX_STALE_S = 12 * 3600   # how old a forecast of an earlier run may get before it counts as unknown
DOWN_S = 20.0             # after a failure, how long nobody asks again
CHECK_RUNS = True         # ask for the state of the weather model, see ``weather_runs``
HOUR = 3600

RECORD_NAMES = {"temperature_c": "temperature_2m", "dewpoint_c": "dew_point_2m",
                "humidity_percent": "relative_humidity_2m", "wind_speed_kmh": "wind_speed_10m",
                "wind_direction_degrees": "wind_direction_10m", "cloud_cover_percent": "cloud_cover",
                "visibility_m": "visibility", "precipitation_mm": "precipitation",
                "surface_pressure_hpa": "surface_pressure"}


class Problem(NamedTuple):
    """Why a forecast is old or missing."""
    reason: str             # quota_exhausted, service_unavailable or cache_unavailable
    retry_at: float | None  # seconds since 1970, if known


class ForecastUnavailable(OSError):
    """Nothing at all is known about the places asked for."""

    def __init__(self, problem: Problem):
        super().__init__({"quota_exhausted": "the weather forecast allowance is used up for now",
                          "cache_unavailable": "the stored weather forecasts cannot be read",
                          }.get(problem.reason, "the weather service did not answer"))
        self.problem = problem


class ForecastRecords(list):
    """Records by place and hour. ``problem`` is set if some are stale or missing for a reason."""
    problem: Problem | None = None


# --- time ---

def _as_utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        # Timestamps here are UTC by contract.
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


# --- downloading ---

@dataclass
class _Job:
    """Places this process has claimed and booked calls for."""
    owner: str
    run: int
    first_day: int  # days since 1970
    last_day: int
    chunks: list[list[tuple[float, float]]]
    bookings: list[int]
    cost: float     # of one place
    purpose: str
    abandoned: bool = False             # whoever wanted it has gone: send nothing more
    refused: QuotaExhausted | None = None
    coordinates: set = field(default_factory=set)


_loop: asyncio.AbstractEventLoop | None = None
_slots: asyncio.Semaphore | None = None
_starting = threading.Lock()


def _downloads() -> asyncio.AbstractEventLoop:
    """One event loop for all downloads of this process, so that they outlive the requests
    that wanted them and together never exceed ``MAX_REQUESTS``."""
    global _loop, _slots
    with _starting:
        if _loop is None:
            _loop, _slots = asyncio.new_event_loop(), asyncio.Semaphore(MAX_REQUESTS)
            threading.Thread(target=_loop.run_forever, name="weather-downloads", daemon=True).start()
        return _loop


async def _ask(client, job: _Job, chunk, booking: int, store: WeatherStore, quota: QuotaManager) -> None:
    """Download one chunk and store the answers, keeping the booking true to what was charged."""
    params = {"latitude": ",".join(str(lat) for lat, _ in chunk), "longitude": ",".join(str(lon) for _, lon in chunk),
              "hourly": ",".join(VARIABLES), "timezone": "UTC",
              "start_date": _iso(job.first_day * 86_400)[:10], "end_date": _iso(job.last_day * 86_400)[:10]}
    for attempt in range(ATTEMPTS):
        again = attempt + 1 < ATTEMPTS
        if attempt:
            await asyncio.sleep(0.25 * 2 ** attempt)
            booking = quota.reserve(job.cost * len(chunk))
        sent = False
        try:
            async with _slots:
                if job.abandoned or job.refused:
                    quota.correct(booking, 0)
                    return
                sent = True
                response = await client.get(BASE_URL, params=params)
        except BaseException as error:
            never_arrived = isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
            if never_arrived or not sent:
                quota.correct(booking, 0)  # otherwise it may have been charged, and stays booked
            if never_arrived and again:
                continue
            raise
        if response.status_code == 429:
            quota.correct(booking, 0)  # refusals are free
            try:
                reason = str(response.json().get("reason", ""))
            except (ValueError, AttributeError):
                reason = ""
            if "concurrent" in reason.lower():
                if again:
                    continue
                response.raise_for_status()
            job.refused = quota.refused(reason)
            raise job.refused
        if response.status_code >= 400:
            quota.correct(booking, 1)
            if response.status_code >= 500 and again:
                continue
            response.raise_for_status()  # a bad request does not improve by asking again
        payload = response.json()
        answers = payload if isinstance(payload, list) else [payload]
        if len(answers) != len(chunk):
            raise ValueError("forecast response does not match the requested coordinates")
        with store.transaction():
            for place, answer in zip(chunk, answers):
                store.keep(place, answer, job.run, job.first_day * 24, (job.last_day + 1) * 24)
        quota.observe(response.headers)
        return


async def _download(job: _Job, store: WeatherStore, quota: QuotaManager) -> Problem | None:
    try:
        with spending_for(job.purpose):
            try:
                async with asyncio.timeout(DOWNLOAD_S), httpx.AsyncClient(timeout=20) as client:
                    results = await asyncio.gather(*(_ask(client, job, chunk, booking, store, quota)
                                                     for chunk, booking in zip(job.chunks, job.bookings)),
                                                   return_exceptions=True)
            except TimeoutError as error:
                results = [error]
        failures = [r for r in results if isinstance(r, BaseException)]
        if not failures:
            return None
        for error in failures:
            if isinstance(error, QuotaExhausted):
                return Problem("quota_exhausted", error.retry_at)
        log.warning("Open-Meteo forecast unavailable: %s: %s", type(failures[0]).__name__, failures[0])
        until = time.time() + DOWN_S
        store.put("down_until", until)
        return Problem("service_unavailable", until)
    finally:
        store.release(job.owner)
        store.prune()


def _claim(store, quota, run, lacking: list, usable: set, first_hour: int, last_hour: int) -> _Job | None:
    """Claim and book what nobody else is downloading, all of it or nothing. ``None`` if
    others have it all in hand. If not everything can be afforded, places with a usable
    older forecast wait, so that the rest of the allowance goes to places with none."""
    today = int(time.time()) // 86_400
    first_day, last_day = min(today, first_hour // 24), max(today + USUAL_DAYS - 1, last_hour // 24)
    cost, owner = cost_of(1, len(VARIABLES), last_day - first_day + 1), uuid.uuid4().hex
    urgent = [c for c in lacking if c not in usable]
    for wanted in (lacking, urgent):
        try:
            with store.transaction():
                points: dict[GridPoint, tuple[float, float]] = {}
                for c in wanted:
                    points.setdefault(store.point_for(*c), c)
                # Somebody may have finished since the caller looked.
                for p, f in store.read(points).items():
                    if f.run >= run and f.covers(first_hour, last_hour):
                        del points[p]
                mine = [points[p] for p in store.claim(points, owner)]
                if not mine:
                    return None
                chunks = [mine[i:i + POINTS_PER_REQUEST] for i in range(0, len(mine), POINTS_PER_REQUEST)]
                quota.check(cost * len(mine))
                bookings = [quota.reserve(cost * len(chunk)) for chunk in chunks]
        except QuotaExhausted:
            if wanted is urgent or not urgent or len(urgent) == len(lacking):
                raise
            continue
        return _Job(owner, run, first_day, last_day, chunks, bookings, cost, purpose.get(), coordinates=set(mine))


async def _check_run(store: WeatherStore, quota: QuotaManager) -> None:
    if not CHECK_RUNS or not weather_runs.check_due(store):
        return
    try:
        quota.reserve(1)
        async with asyncio.timeout(3), httpx.AsyncClient(timeout=3) as client:
            response = await client.get(weather_runs.META_URL)
        response.raise_for_status()
        weather_runs.learn(store, response.json())
    except QuotaExhausted:
        pass
    except (httpx.HTTPError, OSError, TimeoutError, ValueError) as error:
        log.warning("the weather model's state is unavailable (%s); using its schedule", type(error).__name__)


async def _obtain(coordinates: list[tuple[float, float]], first_hour: int, last_hour: int):
    """``(forecast by coordinate, newest run, problem)``, downloading what is lacking."""
    store = weather_store.shared()
    quota = QuotaManager(store)
    await _check_run(store, quota)
    run, problem, tried = weather_runs.known(store), None, set()
    while True:
        where = {c: store.point_for(*c) for c in coordinates}
        have = store.read(set(where.values()))
        found = {c: have[p] for c, p in where.items() if p in have}
        lacking = [c for c in coordinates if c not in tried and not (
            c in found and found[c].run >= run and found[c].covers(first_hour, last_hour))]
        if not lacking:
            break
        down = store.get("down_until") or 0.0
        if down > time.time():
            problem = Problem("service_unavailable", down)
            break
        usable = {c for c in lacking if c in found and found[c].covers(first_hour, last_hour)
                  and _usable(found[c], run)}
        try:
            job = _claim(store, quota, run, lacking, usable, first_hour, last_hour)
        except QuotaExhausted as error:
            problem = Problem("quota_exhausted", error.retry_at)
            break
        if job is None:  # claims run out by themselves, so this ends
            while store.claimed(where[c] for c in lacking):
                await asyncio.sleep(0.05)
            continue
        work = asyncio.run_coroutine_threadsafe(_download(job, store, quota), _downloads())
        try:
            problem = await asyncio.shield(asyncio.wrap_future(work)) or problem
        except asyncio.CancelledError:
            job.abandoned = True
            raise
        tried |= job.coordinates
    return found, run, problem


def _usable(forecast: StoredForecast, run: int) -> bool:
    return forecast.run >= run or time.time() - forecast.retrieved <= MAX_STALE_S


# --- reading ---

def _records(found: dict, run: int, start: datetime, end: datetime) -> ForecastRecords:
    """Canonical point/time records for the coordinates in ``found``."""
    records = ForecastRecords()
    least, most = math.ceil(start.timestamp() / HOUR) - 1, math.floor(end.timestamp() / HOUR) + 1
    for (lat, lon), forecast in found.items():
        if not _usable(forecast, run):
            continue
        a = max(least - forecast.first_hour, 0)
        # float32 on disk: rounding gives back the decimals the service sent
        rows = np.round(forecast.values()[a:max(most + 1 - forecast.first_hour, 0)].astype(float), 2).tolist()
        shared = {"latitude": lat, "longitude": lon, "source": "Open-Meteo", "data_type": "FORECAST",
                  "grid_latitude": forecast.lat, "grid_longitude": forecast.lon,
                  "spatial_resolution": "ECMWF IFS HRES O1280 grid, about 8 km",
                  "model_run": _iso(forecast.run), "retrieved_at": _iso(forecast.retrieved),
                  "stale": forecast.run < run}
        for hour, row in enumerate(rows, forecast.first_hour + a):
            values = dict(zip(VARIABLES, row))
            records.append({**shared, "valid_time": _iso(hour * HOUR),
                            **{name: None if math.isnan(values[v]) else values[v] for name, v in RECORD_NAMES.items()}})
    return records


def _places(points) -> list[tuple[float, float]]:
    return list(dict.fromkeys((round(float(p["lat"]), 5), round(float(p["lon"]), 5)) for p in points))


async def fetch_forecast_for_coordinates(points, start, end) -> ForecastRecords:
    """Hourly forecast records for many places, one hour beyond [start, end] included.

    Timestamps are UTC. ``latitude`` and ``longitude`` are those asked for (to five
    decimals), ``grid_latitude`` and ``grid_longitude`` the model's point they were
    answered from. Coordinates that share a point share its values; the service
    would adjust the temperature (not the visibility) to the height of each, which
    matters in hills only. Raises ``ForecastUnavailable`` if nothing is known."""
    start, end = _as_utc(start), _as_utc(end)
    places, now = _places(points), int(time.time())
    first = int(start.timestamp() // HOUR)
    last = min(math.ceil(end.timestamp() / HOUR), (now // 86_400 + FORECAST_DAYS) * 24 - 1)
    if not places or last < first:
        return ForecastRecords()
    try:
        found, run, problem = await _obtain(places, first, last)
    except sqlite3.Error as error:
        log.error("weather store failed: %s", error)
        raise ForecastUnavailable(Problem("cache_unavailable", None)) from error
    except OSError as error:
        log.error("%s", error)
        raise ForecastUnavailable(Problem("cache_unavailable", None)) from error
    records = _records(found, run, start, end)
    records.problem = problem
    if not records and problem is not None:
        raise ForecastUnavailable(problem)
    return records


async def stored_forecast_for_coordinates(points, start, end, within_deg: float) -> ForecastRecords:
    """What is already stored near each place, at most ``within_deg`` away in latitude and
    longitude. Never asks the service. Places with nothing stored are left out."""
    start, end = _as_utc(start), _as_utc(end)
    try:
        store = weather_store.shared()
        run = weather_runs.known(store)
        near = store.nearest_stored(_places(points), within_deg, time.time() - MAX_STALE_S)
        have = store.read(set(near.values()))
    except (OSError, sqlite3.Error) as error:
        log.error("weather store failed: %s", error)
        raise ForecastUnavailable(Problem("cache_unavailable", None)) from error
    return _records({c: have[p] for c, p in near.items() if p in have}, run, start, end)


async def fetch_weather():
    """Hourly values, by the service's own names, at the sample cities for today and tomorrow (UTC)."""
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=47)
    with spending_for("prototype"):
        records = await fetch_forecast_for_coordinates(
            [{"lat": p["latitude"], "lon": p["longitude"]} for p in LOCATIONS], start, end)
    results = []
    for place in LOCATIONS:
        mine = [r for r in records if (r["latitude"], r["longitude"]) == (place["latitude"], place["longitude"])
                and start <= _as_utc(r["valid_time"]) <= end]
        if not mine:
            raise ForecastUnavailable(records.problem or Problem("service_unavailable", None))
        results.append({**place, "retrieved_at": mine[0]["retrieved_at"], "stale": mine[0]["stale"],
                        "hourly": {"time": [r["valid_time"][:16] for r in mine],
                                   **{v: [r[name] for r in mine] for name, v in RECORD_NAMES.items()}}})
    return results


def quota_status() -> dict | None:
    """The call budget, for the status page; ``None`` if it cannot be read."""
    try:
        return QuotaManager(weather_store.shared()).status()
    except (OSError, sqlite3.Error) as error:
        log.error("weather store failed: %s", error)
        return None


def reset() -> None:
    """Forget the open store, as a new process would."""
    weather_store.reset()
