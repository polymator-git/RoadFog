"""How many Open-Meteo calls the app may still make, across restarts and workers.

The free service allows 600 calls a minute, 5,000 an hour and 10,000 a UTC day
per address, and counts every *place* in a request, not the request: a place costs
``max(1, variables / 10 * max(1, days / 14))``. So nine variables cost one call a
place whether one day is asked for or fifteen, and no batching makes 200
places cost less than 200. (From the service's own source:
``ForecastApiResult.calculateQueryWeight`` and ``RateLimiter``.)

The app keeps to a smaller budget of its own, because other programs may share the
address. Calls are booked *before* they are made, in the store all processes share,
so that parallel requests cannot overspend together. A request that does not fit
is refused whole: half a corridor would be paid for and still leave the routes
without a comparison. Less urgent work stops earlier (``SHARES``).
"""

import logging
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from .weather_store import WeatherStore

log = logging.getLogger(__name__)

MINUTE, HOUR, DAY = 60, 3600, 86_400
# Part of each limit a purpose may use up. What is left is for route searches.
SHARES = {"route": 1.0, "prewarm": 0.7, "prototype": 0.7}

purpose: ContextVar[str] = ContextVar("weather_purpose", default="route")


@contextmanager
def spending_for(name: str):
    """Calls made inside count, and are limited, as ``name`` (one of ``SHARES``)."""
    token = purpose.set(name)
    try:
        yield
    finally:
        purpose.reset(token)


def cost_of(places: int, variables: int, days: int) -> float:
    return places * max(1.0, variables / 10 * max(1.0, days / 14))


class QuotaExhausted(Exception):
    """No call was made: it would not fit the budget, or the service has announced a limit."""

    def __init__(self, scope: str, retry_at: float):
        super().__init__(f"weather call budget for this {scope} is used up")
        self.scope, self.retry_at = scope, retry_at


@dataclass(frozen=True)
class Limits:
    minute: float = 550
    hour: float = 2_000
    day: float = 8_000

    @classmethod
    def from_env(cls, environ=None) -> "Limits":
        environ = os.environ if environ is None else environ
        given = {}
        for field, name in (("minute", "MINUTE"), ("hour", "HOUR"), ("day", "DAY")):
            text = environ.get(f"FOGROUTE_WEATHER_CALLS_PER_{name}", "").strip()
            if text:
                given[field] = float(text)
                if not given[field] >= 0:
                    raise ValueError(f"FOGROUTE_WEATHER_CALLS_PER_{name} must not be negative")
        return cls(**given)


class QuotaManager:
    def __init__(self, store: WeatherStore, limits: Limits | None = None):
        self.store, self.limits = store, limits or Limits.from_env()

    @staticmethod
    def _day_start(now: float) -> float:
        return now // DAY * DAY

    def _windows(self, now: float):
        """``(scope, limit, counted since, window)``. Minute and hour slide, which is stricter than the service."""
        return (("day", self.limits.day, self._day_start(now), DAY),
                ("hour", self.limits.hour, now - HOUR, HOUR),
                ("minute", self.limits.minute, now - MINUTE, MINUTE))

    def _used(self, db, since: float) -> float:
        return db.execute("SELECT COALESCE(SUM(cost), 0) FROM calls WHERE at >= ?", (since,)).fetchone()[0]

    def check(self, cost: float) -> None:
        """Raise ``QuotaExhausted`` if ``cost`` more calls do not fit now."""
        now, share = time.time(), SHARES[purpose.get()]
        if cost > self.limits.minute:
            raise ValueError(f"{cost:.0f} weather calls at once can never fit the limit of {self.limits.minute:g} a minute")
        with self.store.transaction() as db:
            for scope, until in db.execute("SELECT scope, until FROM blocks WHERE until > ? ORDER BY until DESC", (now,)):
                raise QuotaExhausted(scope, until)
            for scope, limit, since, window in self._windows(now):
                # A minute passes soon: shares only protect the longer windows.
                over = self._used(db, since) + cost - limit * (share if window > MINUTE else 1.0)
                if over > 0:
                    raise QuotaExhausted(scope, self._room_at(db, since, window, over, now))

    def reserve(self, cost: float) -> int:
        """Book ``cost`` calls, or raise ``QuotaExhausted`` and book nothing. Returns the booking's number."""
        with self.store.transaction() as db:
            self.check(cost)
            return db.execute("INSERT INTO calls (at, cost, purpose) VALUES (?, ?, ?)",
                              (time.time(), cost, purpose.get())).lastrowid

    def _room_at(self, db, since: float, window: int, over: float, now: float) -> float:
        """When enough earlier calls will have left the window."""
        if window == DAY:
            return since + DAY
        for at, cost in db.execute("SELECT at, cost FROM calls WHERE at >= ? ORDER BY at", (since,)):
            over -= cost
            if over <= 0:
                return at + window
        return now + window

    def correct(self, booking: int, cost: float) -> None:
        """Replace a booking by what the service really charged."""
        with self.store.transaction() as db:
            db.execute("UPDATE calls SET cost = ? WHERE id = ?", (max(cost, 0.0), booking))

    def refused(self, reason: str) -> QuotaExhausted:
        """The service itself said no (429): ask nothing more until its window has passed."""
        now, text = time.time(), reason.lower()
        scope, until = (("day", self._day_start(now) + DAY + MINUTE) if "daily" in text or "tomorrow" in text else
                        ("hour", now // HOUR * HOUR + HOUR + MINUTE) if "hour" in text else
                        ("minute", now + MINUTE))
        with self.store.transaction() as db:
            db.execute("INSERT INTO blocks VALUES (?, ?) ON CONFLICT (scope) DO UPDATE SET until = MAX(until, excluded.until)",
                       (scope, until))
        log.warning("Open-Meteo refused a request (%s); no calls until %s", reason or "no reason given",
                    time.strftime("%H:%M:%SZ", time.gmtime(until)))
        return QuotaExhausted(scope, until)

    def observe(self, headers) -> None:
        """Learn from the service's own count of the day, if it sends one: somebody else
        behind this address may be spending too."""
        try:
            if int(float(headers["X-RateLimit-Window"])) != DAY:
                return
            used = float(headers["X-RateLimit-Limit"]) - float(headers["X-RateLimit-Remaining"])
        except (KeyError, TypeError, ValueError):
            return
        since = self._day_start(time.time())
        with self.store.transaction() as db:
            unseen = used - self._used(db, since)
            if unseen >= 1:
                db.execute("INSERT INTO calls (at, cost, purpose) VALUES (?, ?, 'elsewhere')", (since, unseen))

    def status(self) -> dict:
        now = time.time()
        with self.store.transaction() as db:
            used = {scope: self._used(db, since) for scope, _, since, _ in self._windows(now)}
            by = dict(db.execute("SELECT purpose, SUM(cost) FROM calls WHERE at >= ? GROUP BY purpose",
                                 (self._day_start(now),)))
            block = db.execute("SELECT scope, until FROM blocks WHERE until > ? ORDER BY until DESC", (now,)).fetchone()
        return {"used_today": round(used["day"], 1), "budget_today": self.limits.day,
                "used_last_hour": round(used["hour"], 1), "budget_per_hour": self.limits.hour,
                "resets_at": self._day_start(now) + DAY, "by_purpose": {k: round(v, 1) for k, v in by.items()},
                "refused_by_service_until": block and block[1]}
