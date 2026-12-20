"""Background prefetch of recently active forecast cells (pathfinding/background_refresh.py).

Everything here is mocked: ``weather_offline`` (autouse, tests/conftest.py)
asserts if anything tries to reach open-meteo.com, so these tests can never
spend real quota.
"""
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import pathfinding.environment as environment
from pathfinding.background_refresh import BackgroundRefresher
from pathfinding.environment import OpenMeteoPredictionProvider
from pathfinding.forecast import PredictionQuery
from services.weather_quota import purpose


def _record(points_, start, end, *, delay=0.0, seen_purposes=None):
    if seen_purposes is not None:
        seen_purposes.append(purpose.get())
    hours = []
    t = start
    while t <= end:
        hours.append(t)
        t += timedelta(hours=1)
    return [{"latitude": p["lat"], "longitude": p["lon"], "valid_time": h.isoformat(),
             "source": "Open-Meteo", "temperature_c": 12.0, "dewpoint_c": 11.0,
             "humidity_percent": 96, "wind_speed_kmh": 4, "cloud_cover_percent": 85,
             "visibility_m": 900, "model_run": start.isoformat(), "retrieved_at": start.isoformat(),
             "stale": False} for p in points_ for h in hours]


def fake_fetch(delay=0.0, calls=None, seen_purposes=None, fail_after=None):
    async def _fetch(points_, start, end):
        if calls is not None:
            calls.append(sorted((p["lat"], p["lon"]) for p in points_))
        if delay:
            await asyncio.sleep(delay)
        if fail_after is not None and len(calls or []) > fail_after:
            raise TimeoutError("simulated upstream failure")
        return _record(points_, start, end, seen_purposes=seen_purposes)
    return _fetch


WHEN = datetime(2026, 12, 19, 8, tzinfo=timezone.utc)


def touch(provider, lat, lon, when=WHEN):
    return provider.predict_batch([PredictionQuery(lat, lon, when)])[0]


# --- 1. background refresh of recently requested cells ---------------------

def test_run_once_refreshes_cells_touched_by_a_real_request(monkeypatch):
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=0.0)  # ttl 0: a 2nd touch always re-asks
    touch(provider, 28.6, 77.2)  # a "live route request" touches this cell
    assert len(calls) == 1

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    summary = refresher.run_once()
    assert summary["cells"] == 1
    assert len(calls) == 2  # ttl_s=0 means the refresh found it expired and re-asked


# --- 2. reuse of already cached forecasts -----------------------------------

def test_run_once_does_not_redownload_a_still_fresh_cell(monkeypatch):
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=900.0)  # fresh for 15 minutes
    touch(provider, 28.6, 77.2)
    assert len(calls) == 1

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    # The first cycle widens coverage to the refresher's full horizon (hours
    # the single `touch()` above never asked for), so it legitimately downloads
    # once more -- that is new coverage, not a redundant re-fetch of old data.
    first = refresher.run_once()
    assert first["cells"] == 1
    assert len(calls) == 2
    # A second cycle, right after, asks for exactly that same horizon again:
    # now everything is already fresh, so it must not download anything new.
    second = refresher.run_once()
    assert second["cells"] == 1
    assert len(calls) == 2  # still fresh: no third download


# --- 3. multiple users requesting overlapping corridors ---------------------

def test_overlapping_requests_from_different_users_share_one_active_cell(monkeypatch):
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=900.0)
    # Two different "users" ask about two points that land in the same 0.1deg cell.
    touch(provider, 28.61, 77.21)
    touch(provider, 28.64, 77.24)
    assert len(calls) == 1  # same cell: the second touch was already cached

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    summary = refresher.run_once()
    assert summary["cells"] == 1  # one active cell, not two "users'" worth


# --- 4. duplicate download prevention (concurrent refresh + live request) --

def test_concurrent_refresh_and_live_request_never_download_twice(monkeypatch):
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(delay=0.3, calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=0.0)
    touch(provider, 28.6, 77.2)  # warms the activity tracker, ttl 0 so it's "expired" already
    assert len(calls) == 1

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    results = []

    def run_refresh():
        results.append(("refresh", refresher.run_once()))

    def run_live():
        results.append(("live", touch(provider, 28.6, 77.2)))

    t1, t2 = threading.Thread(target=run_refresh), threading.Thread(target=run_live)
    t1.start()
    time.sleep(0.05)  # let the refresh claim the cell first
    t2.start()
    t1.join()
    t2.join()
    assert len(calls) == 2  # 1 warm-up + 1 shared re-download; the live request waited, not re-fetched


# --- 5. quota exhaustion -----------------------------------------------------

def test_quota_exhaustion_is_caught_and_counted_as_a_failure(monkeypatch):
    """A real exhausted quota surfaces through fetch_forecast_for_coordinates as
    ForecastUnavailable (an OSError) -- see services/weather_api.py: QuotaExhausted
    itself is always caught inside _obtain and converted to a Problem there, so
    nothing above that layer ever sees a raw QuotaExhausted."""
    from services.weather_api import ForecastUnavailable, Problem

    async def exhausted(points_, start, end):
        raise ForecastUnavailable(Problem("quota_exhausted", time.time() + 3600))

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", exhausted)
    provider = OpenMeteoPredictionProvider(cell_deg=0.1)
    result = touch(provider, 28.6, 77.2)  # the live request itself absorbs the failure, unavailable not a crash
    assert result.status == "unavailable"

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    try:
        refresher.run_once()  # environment.py already turns a failed fetch into "unavailable", not a raise
    except Exception:
        pytest.fail("run_once must not propagate a quota failure")


def test_background_refresh_spends_under_the_prewarm_share(monkeypatch):
    seen_purposes = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(seen_purposes=seen_purposes))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=0.0)
    touch(provider, 28.6, 77.2)
    assert seen_purposes[-1] == "route"  # a live request spends under "route"

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    refresher.run_once()
    assert seen_purposes[-1] == "prewarm"  # the background refresh spends under its own share


# --- 6. inactive cells no longer refreshed ----------------------------------

def test_inactive_cells_are_forgotten_and_stop_being_refreshed(monkeypatch):
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=900.0)
    touch(provider, 28.6, 77.2)
    assert len(calls) == 1

    # Backdate the cell's last-seen time past the active window, as if it
    # had not been asked about for a long while.
    cell = provider._cell(28.6, 77.2)
    provider._active[cell] = time.time() - 7200

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, now=lambda: WHEN)
    summary = refresher.run_once()
    assert summary["cells"] == 0
    assert summary["forgotten"] == 1
    assert cell not in provider.active_cells(3600.0)
    assert len(calls) == 1  # no refresh call was made for the now-inactive cell


# --- 7. application shutdown while a refresh is running ---------------------

def test_stop_during_an_in_flight_refresh_returns_promptly(monkeypatch):
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(delay=2.0))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=0.0, timeout_s=10.0)
    touch(provider, 28.6, 77.2)

    refresher = BackgroundRefresher(provider, interval_s=0.05, active_window_s=3600.0)
    refresher.start()
    time.sleep(0.15)  # let a cycle start and begin its 2s download
    t0 = time.perf_counter()
    refresher.stop(timeout_s=5.0)
    wall = time.perf_counter() - t0
    assert not refresher.running
    assert wall < 3.0  # stop() did not have to wait out the full simulated download


def test_stop_without_start_is_a_safe_noop():
    provider = OpenMeteoPredictionProvider(cell_deg=0.1)
    BackgroundRefresher(provider).stop()  # must not raise


# --- 8. background refresh failure (unexpected exception, not a quota one) -

def test_run_loop_survives_an_unexpected_failure_and_keeps_cycling(monkeypatch):
    """RuntimeError is not one of the (httpx.HTTPError, OSError, TimeoutError,
    ValueError) kinds environment.py's own _download already turns into a
    graceful 'unavailable'/stale state -- it is a genuinely unexpected failure
    (e.g. a bug, or a store error that isn't an OSError), and must be caught
    by the refresher's own loop instead of killing the background thread."""
    attempts = []

    async def boom(points_, start, end):
        attempts.append(1)
        raise RuntimeError("the store is unreadable")

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch())
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=0.0)
    touch(provider, 28.6, 77.2)

    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", boom)
    refresher = BackgroundRefresher(provider, interval_s=0.05, active_window_s=3600.0)
    refresher.start()
    time.sleep(0.3)
    refresher.stop(timeout_s=2.0)
    assert refresher.stats["failures"] > 0  # the unexpected exception was caught, not left to kill the thread
    assert len(attempts) > 1  # and the loop kept retrying on later cycles rather than dying after the first
    assert not refresher.running  # stop() still shut it down cleanly afterwards


# --- 10. per-cycle cell cap protects the quota ------------------------------

def test_cycle_respects_max_cells_per_cycle_and_prioritises_recent_cells(monkeypatch):
    """Reproduces the quota-isolation gap from the correctness review: an
    unbounded active-cell set could request enough cells in one cycle to
    exceed the per-minute Open-Meteo budget (550 by default -- see
    services/weather_quota.py), which could starve a live route request
    landing in the same 60-second window. The cap keeps one cycle's request
    safely under that ceiling and defers the rest to a later cycle, newest
    first."""
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1, ttl_s=900.0)
    points = [(28.0 + i, 77.0 + i) for i in range(5)]  # 5 distinct cells; touched oldest (i=0) to newest (i=4)
    for lat, lon in points:
        touch(provider, lat, lon)
    cells = [provider._cell(lat, lon) for lat, lon in points]
    assert len(set(cells)) == 5  # confirms they really are 5 distinct cells, not fewer

    refresher = BackgroundRefresher(provider, active_window_s=3600.0, max_cells_per_cycle=2, now=lambda: WHEN)
    summary = refresher.run_once()
    assert summary["cells"] == 2
    assert summary["deferred"] == 3
    assert refresher.stats["cells_deferred"] == 3

    # calls[0] was the 5 initial touch()es (one HTTP call per distinct cell,
    # issued serially by predict_batch); calls[-1] is the one refresh call.
    refreshed_centres = {tuple(p) for p in calls[-1]}
    expected_centres = {(round((i + 0.5) * provider.cell_deg, 6), round((j + 0.5) * provider.cell_deg, 6))
                        for i, j in cells[-2:]}  # the two most recently touched cells
    assert refreshed_centres == expected_centres


def test_default_max_cells_per_cycle_stays_under_the_default_minute_quota():
    from services.weather_quota import Limits, cost_of
    refresher = BackgroundRefresher(OpenMeteoPredictionProvider(cell_deg=0.1))
    assert cost_of(refresher.max_cells_per_cycle, 9, 1) < Limits().minute


# --- 9. existing routing behaviour is unchanged ------------------------------

def test_predict_batch_contract_is_unchanged(monkeypatch):
    """The new activity tracking must not alter predict_batch's existing
    return values, cache semantics, or stats keys that routing code relies on."""
    calls = []
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake_fetch(calls=calls))
    provider = OpenMeteoPredictionProvider(cell_deg=0.1)
    first = touch(provider, 28.6, 77.2)
    second = touch(provider, 28.6, 77.2)  # cached
    assert first.status == "ok" and first.visibility_m == 900
    assert second == first
    assert len(calls) == 1
    assert set(provider.stats) == {"fetch_calls", "requested_points", "forecast_records", "failures",
                                    "cache_hits", "cache_misses", "unavailable_points"}
