"""Downloaded forecasts and the record of calls, kept on disk.

One SQLite file, shared by every worker, script and restart on this machine:
the weather service counts them all as one client, so they must not each keep
their own memory of what was downloaded and spent. It holds

- ``forecasts``: the hourly values of one grid point (``forecast_grid``), as
  little-endian float32 columns, with the model run they belong to;
- ``aliases``: coordinates the service answered from another point than the nearest;
- ``claims``: points somebody is downloading right now, so nobody else does;
- ``calls``, ``blocks``: what was spent, and limits the service itself announced
  (``weather_quota``); ``state``: the newest model run (``weather_runs``).

Nothing here knows the network. A missing value is stored as nan and read back
as ``None``; a point that was never downloaded is simply not there.
"""

import logging
import os
import sqlite3
import threading
import time
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, NamedTuple

import numpy as np

from .forecast_grid import GridPoint, nearest, position, rows_between

log = logging.getLogger(__name__)

VARIABLES = ("temperature_2m", "relative_humidity_2m", "dew_point_2m", "wind_speed_10m", "wind_direction_10m",
             "cloud_cover", "visibility", "precipitation", "surface_pressure")
KEEP_S = 2 * 86_400      # a forecast this old is of no use to anybody
CLAIM_S = 40.0           # longer than any download is allowed to take
HOUR = 3600

SCHEMA = """
CREATE TABLE IF NOT EXISTS forecasts (
    row INTEGER, col INTEGER, run INTEGER NOT NULL, retrieved REAL NOT NULL,
    asked_from INTEGER NOT NULL, asked_to INTEGER NOT NULL,  -- hours since 1970, the last one excluded
    first_hour INTEGER NOT NULL, lat REAL NOT NULL, lon REAL NOT NULL, data BLOB NOT NULL,
    PRIMARY KEY (row, col)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS aliases (lat5 INTEGER, lon5 INTEGER, row INTEGER, col INTEGER,
    PRIMARY KEY (lat5, lon5)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS claims (row INTEGER, col INTEGER, owner TEXT NOT NULL, until REAL NOT NULL,
    PRIMARY KEY (row, col)) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS calls (id INTEGER PRIMARY KEY, at REAL NOT NULL, cost REAL NOT NULL, purpose TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS calls_at ON calls (at);
CREATE TABLE IF NOT EXISTS blocks (scope TEXT PRIMARY KEY, until REAL NOT NULL);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value REAL NOT NULL);
PRAGMA user_version = 1;
"""


class StoredForecast(NamedTuple):
    point: GridPoint
    run: int            # start of the model run, seconds since 1970
    retrieved: float    # when it was downloaded, seconds since 1970
    asked_from: int
    asked_to: int
    first_hour: int
    lat: float          # as the service reported them
    lon: float
    data: bytes

    def covers(self, first_hour: int, last_hour: int) -> bool:
        """Whether a download that asked for these hours would learn nothing new from asking again."""
        return self.asked_from <= first_hour and last_hour < self.asked_to

    def values(self) -> np.ndarray:
        """One row per hour from ``first_hour``, one column per variable; nan where unknown."""
        return np.frombuffer(zlib.decompress(self.data), "<f4").reshape(-1, len(VARIABLES))


def pack(hourly: dict, hours: int) -> bytes:
    columns = []
    for name in VARIABLES:
        values = [v if isinstance(v, (int, float)) and not isinstance(v, bool) else np.nan for v in hourly.get(name) or []]
        columns.append((values + [np.nan] * hours)[:hours])
    return zlib.compress(np.array(columns, "<f4").T.tobytes(), 6)


def _five(x: float) -> int:
    return round(x * 1e5)


class WeatherStore:
    """Thread-safe; safe to open from several processes. ``path`` None keeps it in memory."""

    def __init__(self, path: Path | None):
        self.path = path
        self._lock = threading.RLock()
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(":memory:" if path is None else path, timeout=5.0, isolation_level=None,
                                   check_same_thread=False)
        if path is not None:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def transaction(self):
        """Read and change together, with every other thread and process kept out."""
        with self._lock:
            if self._db.in_transaction:  # nested: part of the outer one
                yield self._db
                return
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
            self._db.execute("COMMIT")

    # --- forecasts ---

    def point_for(self, lat: float, lon: float) -> GridPoint:
        """The grid point that answers this coordinate, as far as known."""
        with self._lock:
            known = self._db.execute("SELECT row, col FROM aliases WHERE lat5 = ? AND lon5 = ?",
                                     (_five(lat), _five(lon))).fetchone()
        return GridPoint(*known) if known else nearest(lat, lon)

    def read(self, points: Iterable[GridPoint]) -> dict[GridPoint, StoredForecast]:
        found = {}
        with self._lock:
            for p in points:
                row = self._db.execute("SELECT run, retrieved, asked_from, asked_to, first_hour, lat, lon, data"
                                       " FROM forecasts WHERE row = ? AND col = ?", p).fetchone()
                if row is not None:
                    found[p] = StoredForecast(p, *row)
        return found

    def nearest_stored(self, places: list[tuple[float, float]], within_deg: float,
                       since: float) -> dict[tuple[float, float], GridPoint]:
        """For each place the closest stored point, among those at most ``within_deg`` away in
        latitude and in longitude and downloaded after ``since``. Places without one are left out."""
        if not places:
            return {}
        first, last = rows_between(min(a for a, _ in places) - within_deg, max(a for a, _ in places) + within_deg)
        with self._lock:
            points = [GridPoint(*r) for r in self._db.execute(
                "SELECT row, col FROM forecasts WHERE row BETWEEN ? AND ? AND retrieved >= ?", (first, last, since))]
        if not points:
            return {}
        lats, lons = np.array([position(p) for p in points]).T
        near = {}
        for lat, lon in places:
            a, b = np.abs(lats - lat), np.abs(lons - lon)
            away = np.where((a <= within_deg) & (b <= within_deg), a * a + b * b, np.inf)
            best = int(away.argmin())
            if np.isfinite(away[best]):
                near[lat, lon] = points[best]
        return near

    def keep(self, asked: tuple[float, float], answer: dict, run: int, asked_from: int, asked_to: int) -> GridPoint:
        """File one answer of the service under the point it came from."""
        hourly = answer.get("hourly") or {}
        times = hourly.get("time") or []
        first = asked_from
        if times:
            began = datetime.fromisoformat(times[0]).replace(tzinfo=timezone.utc)
            first = int(began.timestamp()) // HOUR
        point = nearest(*asked)
        lat, lon = answer.get("latitude"), answer.get("longitude")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)) \
                and abs(lat - asked[0]) < 0.3 and abs(lon - asked[1]) < 0.3:  # else it names no point near here
            point = nearest(lat, lon)
        else:
            lat, lon = position(point)
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO forecasts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       (*point, run, time.time(), asked_from, asked_to, first, lat, lon, pack(hourly, len(times))))
            if point != nearest(*asked):
                db.execute("INSERT OR REPLACE INTO aliases VALUES (?, ?, ?, ?)", (_five(asked[0]), _five(asked[1]), *point))
        return point

    def prune(self) -> None:
        with self.transaction() as db:
            db.execute("DELETE FROM forecasts WHERE retrieved < ?", (time.time() - KEEP_S,))
            db.execute("DELETE FROM calls WHERE at < ?", (time.time() - KEEP_S,))

    # --- claims ---

    def claim(self, points: Iterable[GridPoint], owner: str) -> list[GridPoint]:
        """Reserve the downloading of ``points``; returns those nobody else holds."""
        now, mine = time.time(), []
        with self.transaction() as db:
            db.execute("DELETE FROM claims WHERE until < ?", (now,))  # left behind by a process that died
            for p in points:
                if db.execute("INSERT OR IGNORE INTO claims VALUES (?, ?, ?, ?)", (*p, owner, now + CLAIM_S)).rowcount:
                    mine.append(p)
        return mine

    def release(self, owner: str) -> None:
        with self.transaction() as db:
            db.execute("DELETE FROM claims WHERE owner = ?", (owner,))

    def claimed(self, points: Iterable[GridPoint]) -> bool:
        now = time.time()
        with self._lock:
            return any(self._db.execute("SELECT 1 FROM claims WHERE row = ? AND col = ? AND until >= ?", (*p, now)).fetchone()
                       for p in points)

    # --- single values ---

    def get(self, key: str) -> float | None:
        with self._lock:
            row = self._db.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row and row[0]

    def put(self, key: str, value: float) -> None:
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO state VALUES (?, ?)", (key, value))


def database_path() -> Path:
    from pathfinding.storage import cache_dir, load_env_file
    load_env_file()
    chosen = os.environ.get("FOGROUTE_WEATHER_DB", "").strip()
    return Path(chosen).expanduser() if chosen else cache_dir() / "weather.sqlite"


_shared: WeatherStore | None = None
_opening = threading.Lock()


def shared() -> WeatherStore:
    """This process's handle on the store. Raises ``OSError`` if it cannot be opened: without
    a record of what was spent, nothing may be spent."""
    global _shared
    with _opening:
        if _shared is None:
            path = database_path()
            try:
                _shared = WeatherStore(path)
            except sqlite3.Error as error:
                raise OSError(f"weather store unavailable: {error}") from error
            log.info("weather store: %s", path)
        return _shared


def reset() -> None:
    """Close the handle; the next use opens the store again."""
    global _shared
    with _opening:
        if _shared is not None:
            _shared.close()
        _shared = None
