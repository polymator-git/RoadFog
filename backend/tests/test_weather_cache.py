"""The shared forecast store, the call budget and the refresh rule, on recorded forecasts."""

import asyncio
import os
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone

import httpx
import numpy as np
import pytest

from pathfinding import forecast_field
from pathfinding.environment import EXPOSURE_FORMULAS, OpenMeteoPredictionProvider
from pathfinding.forecast import PredictionQuery
from pathfinding.schemas import Coordinate
from services import weather_api, weather_runs, weather_store
from services.forecast_grid import GridPoint, columns, nearest, position, rows_between
from services.weather_api import ForecastUnavailable, fetch_forecast_for_coordinates
from services.weather_quota import Limits, QuotaExhausted, QuotaManager, cost_of, spending_for
from weather_service import ANSWERS, HILL, PLACES, RECORDED, SHARED, Clock, Service, points

START, END = RECORDED, RECORDED + timedelta(hours=6)
HOUR = 3600


@pytest.fixture
def clock(monkeypatch):
    return Clock(monkeypatch)


@pytest.fixture
def service(monkeypatch, clock):
    return Service(monkeypatch, clock)


def fetch(places, start=START, end=END):
    return asyncio.run(fetch_forecast_for_coordinates(points(places), start, end))


def used() -> float:
    return weather_api.quota_status()["used_today"]


def by_place(records):
    out = {}
    for r in records:
        out.setdefault((r["latitude"], r["longitude"]), []).append(r)
    return out


# --- grid ---

def test_grid_points_match_the_services_recorded_answers():
    for place, answer in ANSWERS.items():
        said = nearest(answer["latitude"], answer["longitude"])
        a, b = position(said)
        assert abs(a - answer["latitude"]) < 1e-3 and abs(b - answer["longitude"]) < 1e-3
        assert (nearest(*place) == said) == (place != HILL)  # there it prefers a point of a better height


def test_nearest_is_the_closest_grid_point():
    rng = np.random.default_rng(3)
    for lat, lon in zip(rng.uniform(7, 37, 200), rng.uniform(67, 98, 200)):
        p = nearest(lat, lon)
        away = lambda q: (position(q)[0] - lat) ** 2 + (position(q)[1] - lon) ** 2
        around = [GridPoint(p.row + i, (p.column + j)) for i in (-1, 0, 1) for j in range(-8, 9)]
        assert away(p) <= min(map(away, around)) + 1e-12
        first, last = rows_between(position(p)[0] - 1e-6, position(p)[0] + 1e-6)
        assert first == last == p.row
    assert columns(0) == columns(2559) == 20 and columns(1279) == columns(1280) == 5136


# --- store ---

def test_stored_values_are_exactly_the_ones_the_service_sent(service):
    for source in ("download", "store", "store after a restart"):
        if "restart" in source:
            weather_api.reset()
        got = by_place(fetch(PLACES + SHARED + [HILL]))
        assert len(got) == len(PLACES) + 3
        for place in PLACES + [HILL]:
            hourly = ANSWERS[place]["hourly"]
            assert [r["valid_time"] for r in got[place]] == [f"2026-12-19T{h:02}:00:00Z" for h in range(2, 11)]
            for r in got[place]:
                i = hourly["time"].index(r["valid_time"][:16])
                for name, variable in weather_api.RECORD_NAMES.items():
                    assert r[name] == hourly[variable][i], (place, name)
                assert (r["grid_latitude"], r["grid_longitude"]) == (ANSWERS[place]["latitude"], ANSWERS[place]["longitude"])
                assert not r["stale"] and r["model_run"] == "2026-12-18T18:00:00Z"
    assert len(service.requests) == 1


def test_places_on_one_grid_point_are_paid_for_once(service):
    a, b = SHARED
    got = by_place(fetch([a, b, a]))
    assert service.places == [a] and used() == 1
    assert [r["visibility_m"] for r in got[a]] == [r["visibility_m"] for r in got[b]]
    assert [r["visibility_m"] for r in got[b]] == ANSWERS[b]["hourly"]["visibility"][2:11]  # as if asked for itself


def test_only_missing_places_are_asked_for_and_all_days_at_once(service):
    fetch(PLACES[:3])
    fetch(PLACES[:5], START + timedelta(days=1), END + timedelta(days=3))
    assert service.places == PLACES[:5] and used() == 5
    assert {(r["start_date"], r["end_date"]) for r in service.requests} == {("2026-12-19", "2026-12-26")}
    assert len(service.requests[0]["hourly"].split(",")) == 9


def test_a_later_day_than_usual_is_fetched_and_then_kept(service):
    fetch(PLACES[:1])
    fetch(PLACES[:1], START + timedelta(days=11), END + timedelta(days=11))
    fetch(PLACES[:1])
    assert [r["end_date"] for r in service.requests] == ["2026-12-26", "2026-12-30"]


def test_places_without_a_forecast_are_unknown_and_not_asked_again(service):
    nowhere = (10.0, 70.0)
    assert [r["visibility_m"] for r in fetch([nowhere], START.replace(hour=0), START.replace(hour=0))] == [None]
    fetch([nowhere])
    assert len(service.requests) == 1


# --- sharing ---

def test_threads_wanting_the_same_places_share_one_download(service):
    service.delay = 0.3
    out = []
    wants = [PLACES[:6], PLACES[:6], PLACES[3:9], PLACES[2:5]]
    threads = [threading.Thread(target=lambda w=w: out.append((w, fetch(w)))) for w in wants]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(service.places) == sorted(PLACES[:9]) and used() == 9
    assert all(set(by_place(got)) == set(w) for w, got in out) and len(out) == 4


def test_another_process_shares_the_store_and_the_budget(service):
    fetch(PLACES[:4])
    script = ("import asyncio, datetime, sys\nfrom services import weather_api, weather_runs, weather_store\n"
              "weather_api.CHECK_RUNS = False\nweather_runs.known = lambda store, now=None: 0\n"
              "class No:\n def __init__(self, **k): raise SystemExit('asked the service')\n"
              "weather_api.httpx.AsyncClient = No\n"
              "r = asyncio.run(weather_api.fetch_forecast_for_coordinates([{'lat': %r, 'lon': %r}],"
              " datetime.datetime.fromisoformat(%r), datetime.datetime.fromisoformat(%r)))\n"
              "c = weather_store.shared()._db.execute('SELECT SUM(cost) FROM calls').fetchone()[0]\n"
              "print(len(r), c)" % (*PLACES[2], START.isoformat(), START.isoformat()))
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
                          cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert done.stdout.split() == ["3", "4.0"], done.stderr[-800:]


def test_a_dead_process_does_not_block_its_places(service, clock):
    weather_store.shared().claim([nearest(*PLACES[0])], "somebody who crashed")
    clock.pass_time(weather_store.CLAIM_S + 1)
    assert fetch(PLACES[:1])


def test_a_cancelled_request_still_keeps_what_was_paid_for(service):
    service.delay = 0.3

    async def give_up():
        task = asyncio.ensure_future(fetch_forecast_for_coordinates(points(PLACES[:2]), START, END))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(give_up())
    assert len(fetch(PLACES[:2])) == 18 and len(service.requests) == 1 and used() == 2


def test_requests_are_batched_and_few_at_a_time(service, monkeypatch):
    service.delay = 0.05
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_MINUTE", "5000")
    many = [(10 + i * 0.1, 72 + j * 0.2) for i in range(30) for j in range(25)]
    fetch(many)
    assert [len(r["latitude"].split(",")) for r in service.requests] == [100] * 7 + [50]
    assert service.most_at_once <= weather_api.MAX_REQUESTS


# --- refresh ---

def test_schedule_gives_the_newest_complete_run():
    day = datetime(2026, 12, 19, tzinfo=timezone.utc)
    for hour, run in ((0.5, -12), (3, -6), (6.6, -6), (7.8, 0), (12.5, 0), (12.7, 6), (19.5, 6), (19.8, 12), (24.5, 12), (24.7, 18)):
        assert weather_runs.scheduled((day + timedelta(hours=hour)).timestamp()) == (day + timedelta(hours=run)).timestamp(), hour


def test_forecasts_are_downloaded_again_only_after_a_new_model_run(service, clock):
    fetch(PLACES[:2])
    clock.pass_time(4 * HOUR)   # 07:00, the midnight run is not complete yet
    fetch(PLACES[:2])
    assert len(service.requests) == 1
    clock.pass_time(1 * HOUR)
    service.change = lambda v: v + 100
    got = fetch(PLACES[:2])
    assert len(service.requests) == 2 and {r["model_run"] for r in got} == {"2026-12-19T00:00:00Z"}
    assert got[0]["visibility_m"] == ANSWERS[PLACES[0]]["hourly"]["visibility"][2] + 100


def test_the_services_own_word_on_the_run_beats_the_schedule(service, clock, monkeypatch):
    monkeypatch.setattr(weather_api, "CHECK_RUNS", True)
    midnight = int(RECORDED.replace(hour=0).timestamp())
    clock.pass_time(2.6 * HOUR)  # 05:36: published early
    service.meta = {"last_run_initialisation_time": midnight, "last_run_availability_time": midnight + 5.2 * HOUR}
    assert fetch(PLACES[:1])[0]["model_run"] == "2026-12-19T00:00:00Z" and used() == 2
    clock.pass_time(6 * HOUR)  # 11:36: the six o'clock run could be there but is not
    fetch(PLACES[:1])
    assert used() == 3 and len(service.requests) == 1
    clock.pass_time(1.2 * HOUR)  # 12:48: due by schedule, still announced as missing
    assert not fetch(PLACES[:1])[0]["stale"] and len(service.requests) == 1
    service.meta = {"last_run_initialisation_time": "soon"}
    clock.pass_time(HOUR)  # nonsense: the schedule decides
    assert fetch(PLACES[:1])[0]["model_run"] == "2026-12-19T06:00:00Z"


# --- budget ---

def test_cost_follows_the_services_formula():
    assert cost_of(200, 9, 1) == cost_of(200, 9, 15) == 200 and cost_of(1, 9, 16) == pytest.approx(0.9 * 16 / 14)
    assert cost_of(10, 20, 7) == 20 and cost_of(1, 10, 14) == 1


def test_the_budget_defaults_and_settings():
    assert Limits.from_env({}) == Limits(550, 2_000, 8_000)
    assert Limits.from_env({"FOGROUTE_WEATHER_CALLS_PER_DAY": "100"}).day == 100
    with pytest.raises(ValueError):
        Limits.from_env({"FOGROUTE_WEATHER_CALLS_PER_HOUR": "-1"})


def test_budget_windows_and_the_share_of_less_urgent_work(clock):
    quota = QuotaManager(weather_store.WeatherStore(None), Limits(minute=100, hour=250, day=400))
    quota.reserve(100)
    with pytest.raises(QuotaExhausted) as full:
        quota.reserve(1)
    assert full.value.scope == "minute" and full.value.retry_at == pytest.approx(clock.now() + 60, abs=2)
    clock.pass_time(61)
    with spending_for("prewarm"), pytest.raises(QuotaExhausted) as full:
        quota.reserve(80)  # 180 of 250 an hour is over its share
    assert full.value.scope == "hour"
    quota.reserve(100)  # a route search still may
    clock.pass_time(61)
    with pytest.raises(QuotaExhausted):
        quota.reserve(60)
    clock.pass_time(HOUR)
    quota.reserve(100)
    clock.pass_time(61)
    quota.reserve(100)
    clock.pass_time(HOUR)
    with pytest.raises(QuotaExhausted) as full:
        quota.reserve(1)
    assert full.value.scope == "day" and full.value.retry_at == RECORDED.replace(hour=0).timestamp() + 86_400
    clock.pass_time(22 * HOUR)  # midnight UTC
    quota.reserve(100)
    with pytest.raises(ValueError):
        quota.reserve(101)  # never fits, so waiting would not help


def test_parallel_requests_cannot_overspend_together(service, monkeypatch):
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_DAY", "5")
    service.delay = 0.1
    failed = []

    def ask(place):
        try:
            fetch([place])
        except ForecastUnavailable as error:
            failed.append(error.problem.reason)

    threads = [threading.Thread(target=ask, args=(p,)) for p in PLACES[:9]]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(service.places) == 5 and failed == ["quota_exhausted"] * 4 and used() == 5


def test_a_request_that_does_not_fit_spends_nothing(service, monkeypatch):
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_DAY", "8")
    fetch(PLACES[:5])
    got = fetch(PLACES[:9])  # four more than known, three left
    assert got.problem.reason == "quota_exhausted" and used() == 5 and len(service.requests) == 1
    assert set(by_place(got)) == set(PLACES[:5])  # the others are left out, not guessed


def test_when_calls_are_short_unknown_places_come_before_refreshes(service, clock, monkeypatch):
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_DAY", "8")
    fetch(PLACES[:5])
    clock.pass_time(5 * HOUR)  # a new run
    got = by_place(records := fetch(PLACES[:7]))
    assert service.places[5:] == PLACES[5:7] and records.problem.reason == "quota_exhausted"
    assert [got[p][0]["stale"] for p in PLACES[:7]] == [True] * 5 + [False] * 2


def test_old_forecasts_serve_as_stale_until_too_old(service, clock, monkeypatch):
    fetch(PLACES[:1])
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_DAY", "0")
    clock.pass_time(5 * HOUR)
    got = fetch(PLACES[:1])
    assert got.problem.reason == "quota_exhausted" and all(r["stale"] for r in got)
    assert got[0]["retrieved_at"].startswith("2026-12-19T03:00")
    clock.pass_time(8 * HOUR)
    with pytest.raises(ForecastUnavailable):
        fetch(PLACES[:1])


@pytest.mark.parametrize("reason,waits", [
    ("Daily API request limit exceeded. Please try again tomorrow.", 21 * HOUR),
    ("Hourly API request limit exceeded. Please try again in the next hour.", HOUR),
    ("Minutely API request limit exceeded. Please try again in one minute.", 0)])
def test_a_refusal_stops_all_requests_until_its_window_has_passed(service, clock, reason, waits):
    service.status, service.reason = 429, reason
    with pytest.raises(ForecastUnavailable) as no:
        fetch(PLACES[:1])
    assert no.value.problem.reason == "quota_exhausted"
    assert no.value.problem.retry_at == pytest.approx(clock.now() + waits + 60, abs=3)
    service.status = 200
    weather_api.reset()  # not even a restart forgets it
    with pytest.raises(ForecastUnavailable):
        fetch(PLACES[1:2])
    assert len(service.requests) == 1 and used() == 0  # refusals are free
    clock.pass_time(waits + 64)
    assert fetch(PLACES[1:2])


def test_too_many_at_once_is_retried_not_taken_for_an_exhausted_quota(service):
    service.status, service.reason = 429, "Too many concurrent requests"
    threading.Timer(0.3, lambda: setattr(service, "status", 200)).start()
    assert fetch(PLACES[:2]) and used() == 2


def test_failures_are_booked_as_charged_and_not_hammered(service, clock):
    service.error = httpx.ConnectError("down")
    with pytest.raises(ForecastUnavailable) as no:
        fetch(PLACES[:2])
    assert no.value.problem.reason == "service_unavailable" and used() == 0 and len(service.requests) == 3
    with pytest.raises(ForecastUnavailable):
        fetch(PLACES[:2])
    assert len(service.requests) == 3
    clock.pass_time(weather_api.DOWN_S + 1)
    service.error = httpx.ReadTimeout("no answer")  # may have been charged
    with pytest.raises(ForecastUnavailable):
        fetch(PLACES[:2])
    assert len(service.requests) == 4 and used() == 2


def test_calls_made_elsewhere_on_this_address_count_too(service):
    service.headers = {"X-RateLimit-Window": "86400", "X-RateLimit-Limit": "10000", "X-RateLimit-Remaining": "4000"}
    fetch(PLACES[:1])
    assert used() == 6_000 and weather_api.quota_status()["by_purpose"] == {"route": 1, "elsewhere": 5_999}


def test_an_unusable_store_spends_nothing(service, monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setenv("FOGROUTE_WEATHER_DB", str(tmp_path / "file" / "weather.sqlite"))
    weather_api.reset()
    with pytest.raises(ForecastUnavailable) as no:
        fetch(PLACES[:1])
    assert no.value.problem.reason == "cache_unavailable" and not service.requests and weather_api.quota_status() is None


# --- everybody shares ---

def provider(clock, **options):
    return OpenMeteoPredictionProvider(now=lambda: datetime.fromtimestamp(clock.now(), timezone.utc), **options)


def test_the_map_shows_what_routes_loaded_and_never_asks(service, clock):
    source = forecast_field.FieldSource(
        lambda step: provider(clock, cell_deg=step, ttl_s=0.0, retry_s=0.0, stored_only=True),
        lambda p: None if (x := EXPOSURE_FORMULAS["visibility"][0](p, 1.0)) is None else 100 * x)
    area = (28.5, 76.5, 30.0, 77.5)
    empty = forecast_field.field(source, area, START, END)
    assert empty["status"] == "unavailable" and not service.requests
    routes = provider(clock)
    routes.prefetch([Coordinate(*p) for p in PLACES], START, END)
    asked = len(service.places)
    out = forecast_field.field(source, area, START, END)
    assert len(service.places) == asked and out["status"] == "partial" and not out["stale"]
    real = {round(v) for p in PLACES for v in ANSWERS[p]["hourly"]["visibility"]}
    grid, seen = out["grid"], out["frames"][0]["visibility_m"]
    for k, v in enumerate(seen):
        south, west = grid["south"] + k // grid["columns"] * 0.25, grid["west"] + k % grid["columns"] * 0.25
        inside = any(south <= ANSWERS[p]["latitude"] <= south + 0.25 and west <= ANSWERS[p]["longitude"] <= west + 0.25
                     for p in PLACES)
        assert (v is not None) == inside and (v is None or v in real)


def test_the_provider_says_why_a_forecast_is_old_or_missing(service, clock, monkeypatch):
    p, places = provider(clock, ttl_s=0.0, retry_s=0.0), [Coordinate(*x) for x in PLACES[:2]]
    p.prefetch(places[:1], START, START)
    known = p.freshness(places[:1], START, START)
    assert known["problem"] is None and known["model_run"] == datetime(2026, 12, 18, 18, tzinfo=timezone.utc)
    monkeypatch.setenv("FOGROUTE_WEATHER_CALLS_PER_DAY", "0")
    p.prefetch(places, START, START)
    known = p.freshness(places, START, START)
    assert known["missing_share"] == 0.5 and not known["stale"] and known["problem"].reason == "quota_exhausted"
    assert p.predict_batch([PredictionQuery(*PLACES[1], START)])[0].status == "unavailable"
    clock.pass_time(5 * HOUR)
    later = START + timedelta(hours=6)
    p.prefetch(places[:1], later, later)
    assert p.freshness(places[:1], later, later)["stale"]


def test_the_corridor_prototype_uses_the_same_store(service, monkeypatch, clock):
    cities = [{"name": str(k), "latitude": a, "longitude": b} for k, (a, b) in enumerate(PLACES[:3])]
    monkeypatch.setattr(weather_api, "LOCATIONS", cities)

    class Today(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(clock.now(), tz)

    monkeypatch.setattr(weather_api, "datetime", Today)
    fetch(PLACES[:2])
    got = asyncio.run(weather_api.fetch_weather())
    again = asyncio.run(weather_api.fetch_weather())
    assert got == again and service.places == PLACES[:3]
    for place, city in zip(PLACES, got):
        assert city["hourly"]["time"] == ANSWERS[place]["hourly"]["time"] and not city["stale"]
        assert city["hourly"]["visibility"] == ANSWERS[place]["hourly"]["visibility"]
    assert weather_api.quota_status()["by_purpose"] == {"route": 2, "prototype": 1}


def test_loading_one_day_says_nothing_about_the_next(service, clock):
    p, place = provider(clock), Coordinate(*PLACES[0])
    p.prefetch([place], START, START)
    tomorrow = START + timedelta(days=1)
    answer, = p.predict_batch([PredictionQuery(*PLACES[0], tomorrow)])
    assert answer.visibility_m == ANSWERS[PLACES[0]]["hourly"]["visibility"][27] and len(service.requests) == 1
