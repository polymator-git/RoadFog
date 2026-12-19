"""Proactively refreshes the Open-Meteo forecast for cells a route request has
recently touched, so a later nearby request finds a warm cache instead of
paying forecast-acquisition latency on the request path (P4 of the fog audit:
forecast retrieval, not search, dominates route latency).

Deliberately thin: this module owns a thread and a schedule, nothing about
weather. It drives ``OpenMeteoPredictionProvider.prefetch_cells`` (environment.py),
which shares ``_ensure`` with every live request, so a cell already fresh or
already downloading for somebody else is never asked for twice. Downloads
spend under the ``"prewarm"`` quota share (``services.weather_quota.SHARES``),
the same share the existing ``/routing/prewarm`` endpoint already uses, so a
live route request's ``"route"`` share is never starved by this.

Cells are "active" only while a real query (search-time lookup or the
engine's own ``prepare``) has touched them recently; nothing here guesses at
geography on its own. An area left alone for ``active_window_s`` drops out of
the refresh cycle on its own next tick.
"""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from services.weather_quota import spending_for

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_S = 300.0        # how often to re-check and re-refresh active cells
DEFAULT_ACTIVE_WINDOW_S = 1800.0  # how long a cell counts as "recently requested"
DEFAULT_HORIZON_HOURS = 24.0      # how far ahead to keep an active cell's forecast fresh
DEFAULT_MAX_CELLS_PER_CYCLE = 400  # keeps one cycle's quota cost safely under the default per-minute budget (550)


class BackgroundRefresher:
    """Owns one daemon thread that re-``prefetch``es the provider's recently
    active cells every ``interval_s``, and nothing else. Safe to ``start()``
    at most once; ``stop()`` is idempotent and always safe to call."""

    def __init__(self, provider, *, interval_s: float = DEFAULT_INTERVAL_S,
                 active_window_s: float = DEFAULT_ACTIVE_WINDOW_S,
                 horizon_hours: float = DEFAULT_HORIZON_HOURS,
                 max_cells_per_cycle: int = DEFAULT_MAX_CELLS_PER_CYCLE,
                 now=lambda: datetime.now(timezone.utc)):
        if interval_s <= 0 or active_window_s <= 0 or horizon_hours <= 0:
            raise ValueError("interval_s, active_window_s and horizon_hours must be positive")
        if max_cells_per_cycle <= 0:
            raise ValueError("max_cells_per_cycle must be positive")
        self.provider = provider
        self.interval_s, self.active_window_s, self.horizon_hours = interval_s, active_window_s, horizon_hours
        self.max_cells_per_cycle = max_cells_per_cycle
        self._now = now
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.stats = {"cycles": 0, "cells_refreshed": 0, "cells_forgotten": 0, "failures": 0, "cells_deferred": 0}

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        """Starts the refresh thread. Does nothing if already started."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="fogroute-background-refresh", daemon=True)
        self._thread.start()

    def stop(self, timeout_s: float = 5.0) -> None:
        """Signals the thread to stop and waits up to ``timeout_s`` for it to
        finish its current cycle. A cycle in progress checks ``stop`` between
        cells, so it unwinds promptly rather than finishing every cell."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout_s)
            if not self._thread.is_alive():
                self._thread = None

    def _run(self) -> None:
        # Waits first: the provider needs at least one real request before
        # there is anything active to refresh.
        while not self._stop.wait(self.interval_s):
            try:
                self.run_once()
            except Exception:
                self.stats["failures"] += 1
                log.warning("background forecast refresh failed", exc_info=True)

    def run_once(self) -> dict:
        """One refresh cycle, callable directly (tests, or an explicit trigger).
        Returns a small summary; never raises on a failed download — ``prefetch_cells``
        itself already turns a failed fetch into a per-cell ``unavailable``/stale
        state without raising, so a caught exception here means something else
        (e.g. a quota or store error) and is still swallowed by ``_run``."""
        forgotten = self.provider.forget_inactive(self.active_window_s)
        self.stats["cells_forgotten"] += forgotten
        total_active = len(self.provider.active_cells(self.active_window_s))
        cells = self.provider.active_cells(self.active_window_s, limit=self.max_cells_per_cycle)
        deferred = total_active - len(cells)
        self.stats["cells_deferred"] += deferred
        if deferred:
            log.info("background refresh deferred %d of %d active cells to a later cycle (max_cells_per_cycle=%d)",
                     deferred, total_active, self.max_cells_per_cycle)
        if not cells:
            self.stats["cycles"] += 1
            return {"cells": 0, "forgotten": forgotten, "deferred": deferred}
        start = self._now().astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=self.horizon_hours)
        with spending_for("prewarm"):
            self.provider.prefetch_cells(cells, start, end, stop=self._stop.is_set,
                                         timeout_s=self.interval_s, mark_active=False)
        self.stats["cycles"] += 1
        self.stats["cells_refreshed"] += len(cells)
        return {"cells": len(cells), "forgotten": forgotten, "deferred": deferred}
