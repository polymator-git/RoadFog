"""The map's area forecast. ``forecast`` stands in for the weather service."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pathfinding import environment, forecast_field
from pathfinding.environment import OpenMeteoPredictionProvider, visibility_fog_seconds
from pathfinding.forecast_field import MAX_CELLS, FieldSource, choose_grid
from pathfinding.visibility import BANDS
from test_fog_integration import NOW, Forecast, record

AREA = {"south": 28.3, "west": 76.6, "north": 30.9, "east": 77.4}
HOURS = {"start": "2026-12-19T14:10:00+00:00", "end": "2026-12-19T17:30:00+00:00"}


class Weather(Forecast):
    clouds = staticmethod(lambda lat, lon, when: 40.0)

    async def __call__(self, points, start, end):
        out = await super().__call__(points, start, end)
        for r in out:
            when = datetime.fromisoformat(r["valid_time"].replace("Z", "+00:00"))
            r["cloud_cover_percent"] = self.clouds(r["latitude"], r["longitude"], when)
        return out


@pytest.fixture
def weather(monkeypatch):
    fake = Weather()
    monkeypatch.setattr(environment, "fetch_forecast_for_coordinates", fake)
    return fake


@pytest.fixture
def client(weather):
    clock = {"now": NOW}
    forecast_field.configure(FieldSource(
        lambda step: OpenMeteoPredictionProvider(cell_deg=step, now=lambda: clock["now"], ttl_s=0.0, retry_s=0.0),
        lambda p: None if (rate := visibility_fog_seconds(p, 1.0)) is None else 100 * rate))
    app = FastAPI()
    app.include_router(forecast_field.router)
    yield TestClient(app)
    forecast_field.configure(None)


def ask(client, **changes):
    return client.get("/api/v1/forecast/field", params={**AREA, **HOURS, **changes})


def test_frames_are_the_forecasts_own_hours_and_values(client, weather):
    weather.visibility = lambda lat, lon, when: 400.0 if lat > 30 else 20_000.0
    weather.clouds = lambda lat, lon, when: float(when.hour)
    out = ask(client).json()
    assert out["status"] == "ok" and out["fog_coverage"] == 1 and not out["stale"] and not out["synthetic"]
    assert [f["valid_time"][11:16] for f in out["frames"]] == ["14:00", "15:00", "16:00", "17:00", "18:00"]
    grid = out["grid"]
    assert grid["south"] <= AREA["south"] and grid["south"] + grid["rows"] * grid["step_deg"] >= AREA["north"]
    for frame, hour in zip(out["frames"], range(14, 19)):
        assert set(frame["cloud_cover_percent"]) == {hour}
        for k, (seen, index) in enumerate(zip(frame["visibility_m"], frame["fog_index"])):
            north = grid["south"] + (k // grid["columns"] + 0.5) * grid["step_deg"] > 30
            assert (seen, index) == ((400, 95.0) if north else (20_000, 0.0))


def test_squares_without_a_forecast_stay_empty(client, weather):
    weather.visibility = lambda lat, lon, when: None if lat < 29 else 900.0
    weather.clouds = lambda lat, lon, when: None if lon < 77 else 80.0
    out = ask(client).json()
    assert out["status"] == "partial" and 0 < out["fog_coverage"] < 1
    frame, columns = out["frames"][0], out["grid"]["columns"]
    for k, (index, clouds) in enumerate(zip(frame["fog_index"], frame["cloud_cover_percent"])):
        lat, lon = AREA["south"] // 0.25 * 0.25 + (k // columns + 0.5) * 0.25, 76.5 + (k % columns + 0.5) * 0.25
        assert (index is None) == (lat < 29)
        # The stand-in has no humidity problem: combined risk is known, so clouds do not depend on visibility.
        assert (clouds is None) == (lon < 77)


def test_hours_past_the_forecast_are_left_out(client):
    last = NOW.replace(hour=0) + timedelta(days=7)
    out = ask(client, start=(last - timedelta(hours=2)).isoformat(), end=(last + timedelta(hours=3)).isoformat()).json()
    assert out["status"] == "partial"
    assert max(datetime.fromisoformat(f["valid_time"]) for f in out["frames"]) <= last
    gone = ask(client, start=(last + timedelta(hours=2)).isoformat(), end=(last + timedelta(hours=3)).isoformat()).json()
    assert gone["status"] == "unavailable" and gone["frames"] == []


def test_an_outage_is_stale_or_unavailable_never_clear(client, weather):
    weather.down = True
    out = ask(client).json()
    assert out["status"] == "unavailable"
    assert all(x is None for f in out["frames"] for x in f["fog_index"] + f["cloud_cover_percent"])
    weather.down = False
    assert ask(client).json()["status"] == "ok"
    weather.down = True
    old = ask(client).json()
    assert old["status"] == "ok" and old["stale"] and old["retrieved_at"]


def test_the_grid_coarsens_with_the_area_and_lies_on_fixed_lines():
    for area, step in (((28.3, 76.6, 30.9, 77.4), 0.25), ((12.5, 76.0, 29.0, 79.0), 0.5), ((8.0, 68.0, 37.0, 97.0), 2.0)):
        found, i, j, rows, columns = choose_grid(*area)
        assert found == step and rows * columns <= MAX_CELLS
        assert i * step <= area[0] and (i + rows) * step >= area[2] and j * step <= area[1]
    with pytest.raises(ValueError):
        choose_grid(-80, -170, 80, 170)


def test_bad_requests_and_no_source(client):
    assert ask(client, north=20.0).status_code == 422
    assert ask(client, south=-80, west=-170, north=80, east=170).status_code == 422
    assert ask(client, end="2026-12-25T00:00:00+00:00").status_code == 422
    assert ask(client, start="2026-12-19T14:10:00").status_code == 422
    forecast_field.configure(None)
    assert ask(client).status_code == 503


def test_cells_use_the_route_planners_visibility_scale():
    from pathfinding.forecast_field import visibility_scale
    assert [b["id"] for b in visibility_scale()["bands"]] == [b.id for b in BANDS]
