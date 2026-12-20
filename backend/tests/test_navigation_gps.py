"""Navigation from a real receiver: following a chosen route, GPS noise, and
confirmed rerouting (``pathfinding.navigation``).

The fork network (``test_time_dependent``): P - S - X - T - Q runs along
latitude 28.0; a detour S - A - X bends 550 m north through A.
"""

from datetime import datetime, timedelta, timezone

import pytest

from pathfinding import navigation
from test_api import body
from test_fog_integration import http

STRAIGHT = [[28.0, 76.995], [28.0, 77.0], [28.0, 77.01], [28.0, 77.02], [28.0, 77.025]]
A = (28.005, 77.005)  # on the detour, 555 m from the straight road
T0 = datetime.now(timezone.utc)


@pytest.fixture(autouse=True)
def clean_app():
    yield
    import main
    main.app.dependency_overrides.clear()
    navigation._sessions.clear()


def start(c, *, simulated=False, follow=STRAIGHT, refresh_forecast=False):
    b = body()
    b["options"]["include_geometry"] = False
    started = c.post("/api/v1/navigation/start", json={"route": b, "simulated": simulated, "follow": follow,
                                                       "refresh_forecast": refresh_forecast})
    assert started.status_code == 200, started.text
    global T0
    T0 = datetime.now(timezone.utc)  # fix times count from the session's start, as a device's would
    return started.json()


def fix(c, trip, point, at_s, **extra):
    r = c.post(f"/api/v1/navigation/{trip['session_id']}/location",
               json={"lat": point[0], "lon": point[1], "timestamp": (T0 + timedelta(seconds=at_s)).isoformat(),
                     **extra})
    assert r.status_code == 200, r.text
    return r.json()


def test_the_threshold_grows_with_the_stated_accuracy():
    assert navigation.off_route_threshold_m(None) == navigation.OFF_ROUTE_M
    assert navigation.off_route_threshold_m(5) == navigation.OFF_ROUTE_MIN_M
    assert navigation.off_route_threshold_m(40) == 100.0


def test_a_chosen_route_is_followed_without_planning(monkeypatch):
    from pathfinding import api
    calls = []
    monkeypatch.setattr(api, "optimize", lambda *a, **k: calls.append(1))
    c = http()
    trip = start(c)
    assert trip["following"] == "given" and trip["route"] is None and calls == []
    assert trip["poll_interval_s"] is None  # no forecast refresh asked for
    on = fix(c, trip, (28.0, 77.004), 5, accuracy_m=8)
    assert (on["rerouted"], on["reason"], on["distance_from_route_m"]) == (False, "on_route", 0.0)
    assert on["remaining_route"] is None  # the client has the route it chose


def test_real_and_simulated_positions_stay_labelled():
    c = http()
    real = start(c, simulated=False)
    assert real["simulated"] is False and real["warning"] is None
    assert fix(c, real, (28.0, 77.0), 1, accuracy_m=10)["simulated"] is False
    simulated = start(c, simulated=True)
    assert simulated["simulated"] is True and simulated["warning"] == "SIMULATED LOCATION"
    assert fix(c, simulated, (28.0, 77.0), 1)["simulated"] is True


def test_gps_wander_near_the_road_never_reroutes():
    """Fixes 30-45 m off the road with 15 m accuracy (threshold 50 m), for ten minutes."""
    c = http()
    trip = start(c)
    for k in range(60):
        lat = 28.0 + (0.0003 if k % 2 else -0.0004)  # 33 m north, 44 m south
        r = fix(c, trip, (lat, 77.001 + k * 0.0003), 10 * k, accuracy_m=15)
        assert not r["rerouted"] and r["reason"] == "on_route", r


def test_inaccurate_fixes_decide_nothing():
    c = http()
    trip = start(c)
    for k in range(6):
        r = fix(c, trip, A, 20 + 5 * k, accuracy_m=250)  # a fix at A, but "somewhere within 250 m"
        assert (r["rerouted"], r["reason"], r["off_route_fixes"]) == (False, "poor_accuracy", 0)
        assert "distance_from_route_m" not in r


def test_one_good_fix_back_on_the_road_clears_the_count():
    c = http()
    trip = start(c)
    assert fix(c, trip, A, 20, accuracy_m=10)["reason"] == "off_route_unconfirmed"
    assert fix(c, trip, A, 25, accuracy_m=10)["off_route_fixes"] == 2
    assert fix(c, trip, (28.0, 77.006), 30, accuracy_m=10)["reason"] == "on_route"
    assert fix(c, trip, A, 35, accuracy_m=10)["off_route_fixes"] == 1
    r = fix(c, trip, A, 40, accuracy_m=10)
    assert not r["rerouted"] and r["off_route_fixes"] == 2


def test_quick_fixes_must_also_span_the_confirmation_time():
    c = http()
    trip = start(c)
    for t in (20, 21, 22, 23):
        assert fix(c, trip, A, t, accuracy_m=10)["reason"] == "off_route_unconfirmed"
    r = fix(c, trip, A, 20 + navigation.OFF_ROUTE_CONFIRM_S, accuracy_m=10)
    assert r["rerouted"] and r["reason"] == "off_route"


def test_a_confirmed_departure_replans_from_where_the_vehicle_is():
    c = http()
    trip = start(c)
    for t in (20, 26):
        assert not fix(c, trip, A, t, accuracy_m=10)["rerouted"]
    r = fix(c, trip, A, 32, accuracy_m=10, heading_deg=120.0, speed_mps=8.0)
    assert r["rerouted"] and r["reason"] == "off_route" and r["off_route_fixes"] == 0
    plan = r["remaining_route"]
    assert plan["status"] == "ok"
    line = next(x for x in plan["routes"] if x["id"] == plan["recommended"])["geometry"]
    assert navigation.distance_to_line_m(navigation.Coordinate(*A), line[:2]) < 60  # starts where the vehicle is
    # The new route is followed from now on: A is on it.
    after = fix(c, trip, A, 34, accuracy_m=10)
    assert (after["rerouted"], after["reason"]) == (False, "on_route")
    assert after["remaining_route"] is None  # sent once, with the reroute
    status = c.get(f"/api/v1/navigation/{trip['session_id']}").json()
    assert status["updates"] == 1 and status["following"] is False


def test_without_forecast_refresh_driving_along_never_replans():
    c = http()
    trip = start(c, refresh_forecast=False)
    r = fix(c, trip, (28.0, 77.01), navigation.REFRESH_S + 60, accuracy_m=10)
    assert not r["rerouted"] and r["reason"] == "on_route"


def test_stopping_ends_the_session():
    c = http()
    trip = start(c)
    assert c.delete(f"/api/v1/navigation/{trip['session_id']}").json() == {"session_id": trip["session_id"],
                                                                           "stopped": True}
    late = c.post(f"/api/v1/navigation/{trip['session_id']}/location",
                  json={"lat": 28.0, "lon": 77.0, "timestamp": T0.isoformat()})
    assert late.status_code == 404 and late.json()["detail"]["code"] == "navigation_not_found"


@pytest.mark.parametrize("bad", [{"accuracy_m": -1}, {"heading_deg": 360}, {"speed_mps": -2}, {"lat": 91}])
def test_impossible_fixes_are_refused(bad):
    c = http()
    trip = start(c)
    r = c.post(f"/api/v1/navigation/{trip['session_id']}/location",
               json={"lat": 28.0, "lon": 77.0, "timestamp": T0.isoformat(), **bad})
    assert r.status_code == 422


@pytest.mark.parametrize("follow", [[[28.0, 77.0]], [[28.0, 77.0], [95.0, 77.0]]])
def test_a_route_to_follow_must_be_a_line_on_earth(follow):
    b = body()
    r = http().post("/api/v1/navigation/start", json={"route": b, "simulated": False, "follow": follow})
    assert r.status_code == 422


def test_a_refused_replan_is_not_retried_with_every_report(monkeypatch):
    from fastapi import HTTPException
    from pathfinding import api
    calls = []

    def refuse(*args, **kwargs):
        calls.append(1)
        raise HTTPException(504, {"code": "timeout", "message": "routing exceeded its time budget"})

    c = http()
    trip = start(c)
    monkeypatch.setattr(api, "optimize", refuse)
    for t in (20, 26, 32):
        r = c.post(f"/api/v1/navigation/{trip['session_id']}/location",
                   json={"lat": A[0], "lon": A[1], "timestamp": (T0 + timedelta(seconds=t)).isoformat(),
                         "accuracy_m": 10})
    assert r.status_code == 504 and calls == [1]
    for t in (35, 38, 41):  # still off the road, within the gap after the failed attempt
        assert fix(c, trip, A, t, accuracy_m=10)["reason"] == "off_route_retry_pending"
    assert calls == [1]
    c.post(f"/api/v1/navigation/{trip['session_id']}/location",
           json={"lat": A[0], "lon": A[1], "timestamp": (T0 + timedelta(seconds=48)).isoformat(), "accuracy_m": 10})
    assert calls == [1, 1]  # tried again once the gap had passed


def test_a_trip_over_the_size_limit_cannot_start_even_with_a_given_route(monkeypatch):
    from pathfinding import api
    monkeypatch.setattr(api, "MAX_TRIP_KM", 0.5)  # the fork trip is about 2.9 km
    b = body()
    r = http().post("/api/v1/navigation/start", json={"route": b, "simulated": False, "follow": STRAIGHT})
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "trip_too_long"
    assert navigation._sessions == {}
