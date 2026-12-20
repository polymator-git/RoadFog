"""Which run of the weather model is the newest one the service can serve.

A forecast only changes when the model has run again: IFS starts every six hours
and needs about six more before all its steps are published. Until then another
download returns the same numbers and costs the same calls.

The service publishes the state of each model in a small file (``META_URL``). It is
read only while a run is due, at most every ``CHECK_EVERY_S``, and only when
somebody wants a forecast. If it cannot be read, ECMWF's published schedule
decides. Either way ``SETTLE_S`` is added, because the service recommends
waiting ten minutes until all its servers have a new run.
"""

import logging
import time

from .weather_store import WeatherStore

log = logging.getLogger(__name__)

META_URL = "https://api.open-meteo.com/data/ecmwf_ifs/static/meta.json"
HOUR = 3600
RUN_EVERY_S = 6 * HOUR
SETTLE_S = 600
CHECK_EVERY_S = 900
EARLIEST_S = 5 * HOUR                # nobody has a run sooner after its start than this
# Last forecast step published, by starting hour (ECMWF dissemination schedule).
COMPLETE_S = {0: 7 * HOUR + 2040, 6: 6 * HOUR + 1620, 12: 7 * HOUR + 2040, 18: 6 * HOUR + 1620}


def scheduled(now: float) -> int:
    """The newest run that should be complete by the published schedule."""
    run = int(now) // RUN_EVERY_S * RUN_EVERY_S
    while run + COMPLETE_S[run % 86_400 // HOUR] + SETTLE_S > now:
        run -= RUN_EVERY_S
    return run


def possible(now: float) -> int:
    """The newest run that could be available at the very earliest."""
    return int(now - EARLIEST_S) // RUN_EVERY_S * RUN_EVERY_S


def known(store: WeatherStore, now: float | None = None) -> int:
    """The newest run as far as known, without asking.

    Straight after a check the service's word beats the schedule, so a late run is
    waited for. Without a recent one the schedule counts, and never goes back."""
    now = time.time() if now is None else now
    told, heard = store.get("run"), store.get("run_heard")
    if told is not None and heard is not None and now - heard <= 2 * CHECK_EVERY_S:
        return int(told)
    return max(scheduled(now), int(told or 0))


def check_due(store: WeatherStore) -> bool:
    """Whether to read the model's state now. Says yes to one caller only."""
    now = time.time()
    with store.transaction():
        if int(store.get("run") or 0) >= possible(now) or now - (store.get("run_checked") or 0.0) < CHECK_EVERY_S:
            return False
        store.put("run_checked", now)
        return True


def learn(store: WeatherStore, meta: dict) -> None:
    """Take in the service's account of the model. Ignores anything implausible."""
    now = time.time()
    try:
        run, available = int(meta["last_run_initialisation_time"]), float(meta["last_run_availability_time"])
    except (KeyError, TypeError, ValueError):
        log.warning("the weather model's state could not be read; using its schedule")
        return
    if run % RUN_EVERY_S or not now - 3 * 86_400 < run <= available <= now + HOUR:
        log.warning("the weather model's state is implausible; using its schedule")
        return
    if available + SETTLE_S > now:  # published, but not on every server yet
        run -= RUN_EVERY_S
    with store.transaction():
        store.put("run", max(run, int(store.get("run") or 0)))
        store.put("run_heard", now)
