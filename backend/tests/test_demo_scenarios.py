"""Simulated fog scenarios: the provider, the guards, and (with a built store,
``-m regional``) the decisions the real engine makes in each scenario."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from pathfinding import api
from pathfinding.forecast import PredictionQuery
from pathfinding.scenarios import (CLEAR_M, MODEL_NAME, NH44_SPOT, SCENARIOS, Patch, ScenarioFogProvider,
                                   register_demo_scenarios, scenario_patches)
from pathfinding.visibility import severity

DEPART = datetime(2026, 12, 21, 0, 30, tzinfo=timezone.utc)  # 06:00 in India


def ask(provider, lat, lon, hours):
    return provider.predict_batch([PredictionQuery(lat, lon, DEPART + timedelta(hours=hours))])[0]


def test_patches_give_their_visibility_and_clear_air_elsewhere():
    later = Patch(30.0, 77.0, 5_000, 60.0, from_h=2.0, to_h=4.0)
    provider = ScenarioFogProvider([Patch(29.0, 77.0, 5_000, 300.0), later], DEPART)
    assert ask(provider, 29.0, 77.0, 1).visibility_m == 300.0
    assert ask(provider, 29.2, 77.0, 1).visibility_m == CLEAR_M  # 22 km away
    assert ask(provider, 30.0, 77.0, 1).visibility_m == CLEAR_M  # not formed yet
    assert ask(provider, 30.0, 77.0, 3).visibility_m == 60.0
    assert ask(provider, 30.0, 77.0, 5).visibility_m == CLEAR_M  # lifted
    assert provider.synthetic and ask(provider, 29.0, 77.0, 1).source == "simulated-scenario"


def test_a_snapshot_sees_the_fog_as_it_is_at_departure():
    later = Patch(30.0, 77.0, 5_000, 60.0, from_h=2.0)
    assert ask(ScenarioFogProvider([later], DEPART, snapshot=True), 30.0, 77.0, 3).visibility_m == CLEAR_M


def test_visibility_can_be_replaced_for_every_patch():
    patches = scenario_patches(SCENARIOS["A"], 400.0)
    assert [p.visibility_m for p in patches] == [400.0] * len(SCENARIOS["A"].patches)
    assert scenario_patches(SCENARIOS["A"], None) == SCENARIOS["A"].patches
    with pytest.raises(ValueError):
        scenario_patches(SCENARIOS["A"], 0)


class NeverPlan:
    def plan(self, *args, **kwargs):
        raise AssertionError("a refused scenario must not be routed")


def body(scenario="A", origin=None, **exposure):
    s = SCENARIOS.get(scenario) or SCENARIOS["A"]
    o = origin or s.origin
    return api.OptimizeRouteRequest(
        origin={"lat": o[0], "lon": o[1]}, destination={"lat": s.destination[0], "lon": s.destination[1]},
        departure_time=DEPART, exposure={"model": MODEL_NAME, "scenario": scenario, **exposure})


def test_the_simulation_needs_a_named_scenario_and_its_own_trip(monkeypatch):
    monkeypatch.delenv("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE", raising=False)
    register_demo_scenarios()
    with pytest.raises(HTTPException) as refused:
        api.optimize(body(scenario="Z"), NeverPlan())
    assert refused.value.status_code == 422 and "name a scenario" in refused.value.detail["message"]
    with pytest.raises(HTTPException) as refused:
        api.optimize(body(origin=(28.4595, 77.0266)), NeverPlan())  # Gurugram, not Delhi
    assert "does not match" in refused.value.detail["message"]
    # Other synthetic models stay refused while synthetic exposure is off.
    with pytest.raises(HTTPException) as refused:
        api.optimize(api.OptimizeRouteRequest(origin={"lat": 28.6, "lon": 77.2}, destination={"lat": 30.7, "lon": 76.8},
                                              exposure={"model": "synthetic"}), NeverPlan())
    assert refused.value.detail["code"] == "synthetic_exposure_disabled"


# --- the decisions, on the real northern store -----------------------------

def plan(scenario, *, visibility=None, snapshot=False, fog_weight=1.0):
    from pathfinding.regions import RegionRegistry, load_regions
    from pathfinding.optimizer import RoutingEngine
    from pathfinding.schemas import Coordinate

    registry = RegionRegistry(load_regions())
    s = SCENARIOS[scenario]
    try:
        provider = registry.select(Coordinate(*s.origin), Coordinate(*s.destination))
    except Exception:
        pytest.skip("no built store covers Delhi to Chandigarh")
    register_demo_scenarios()
    request = api.OptimizeRouteRequest(
        origin={"lat": s.origin[0], "lon": s.origin[1]}, destination={"lat": s.destination[0], "lon": s.destination[1]},
        departure_time=DEPART,
        exposure={"model": MODEL_NAME, "scenario": scenario, "scenario_visibility_m": visibility,
                  "scenario_snapshot": snapshot},
        preferences={"time_weight": 1, "exposure_weight": fog_weight, "max_extra_minutes": 45, "max_extra_ratio": None},
        options={"include_geometry": True, "include_segments": True, "alternatives": 2, "time_budget_s": 60})
    return api.optimize(request, RoutingEngine(lambda a, b: provider))


def by_id(answer, route_id):
    return next(r for r in answer["routes"] if r["id"] == route_id)


def fastest(answer):
    return next(r for r in answer["routes"] if "fastest" in r["roles"])


def recommended(answer):
    return by_id(answer, answer["recommended"])


def check_consistency(answer):
    """Every number shown is the engine's own: totals add up, and fog cost agrees
    with the visibility predicted on each segment."""
    for route in answer["routes"]:
        cost, segments = route["cost_breakdown"], route["segments"]
        assert cost["total_s"] == pytest.approx(cost["time_s"] + cost["fog_s"], abs=0.5)
        assert cost["fog_s"] == pytest.approx(cost["fog_weight"] * route["exposure"]["value"], abs=0.5)
        assert sum(s["exposure"] for s in segments) == pytest.approx(route["exposure"]["value"], abs=1.0)
        # Segment colours come from the visibility predicted there, and cost follows it.
        # Fog risk is counted over free-flow seconds (fog_risk_basis "distance"), so
        # slowing in fog lengthens the drive without adding to it.
        from_visibility = sum(severity(s["predicted_visibility_m"]) * s["free_flow_s"] for s in segments)
        assert route["fog_delay_s"] == pytest.approx(sum(s["duration_s"] - s["free_flow_s"] for s in segments), abs=2)
        assert from_visibility == pytest.approx(route["exposure"]["value"], rel=0.1, abs=30)
        for s in segments:
            assert s["fog_risk_rate"] == pytest.approx(severity(s["predicted_visibility_m"]), abs=1e-3)
    assert answer["synthetic_exposure"] is True and answer["scenario"]["simulated"] is True
    assert any("SYNTHETIC" in w for w in answer["warnings"])


@pytest.mark.regional
def test_a_dense_fog_makes_a_longer_clear_road_win():
    answer = plan("A")
    check_consistency(answer)
    best, quick = recommended(answer), fastest(answer)
    assert best is not quick, "the fastest road through dense fog should lose"
    assert best["fog_summary"]["worst_band"] == "clear" and quick["fog_summary"]["worst_band"] in ("dense", "very_dense")
    assert best["total_s"] > quick["total_s"]  # it really is slower
    assert 0 < quick["vs_recommended"]["break_even_fog_weight"] < 1  # balanced weights are past the tipping point


@pytest.mark.regional
def test_the_same_fog_everywhere_leaves_the_fastest_road_best():
    answer = plan("B")
    check_consistency(answer)
    assert recommended(answer) is fastest(answer)
    assert all(row["winner"] == answer["recommended"] for row in answer["weight_sensitivity"])


@pytest.mark.regional
def test_fog_is_priced_when_the_vehicle_gets_there():
    timed, frozen = plan("C"), plan("C", snapshot=True)
    check_consistency(timed)
    assert recommended(timed) is not fastest(timed)
    assert recommended(timed)["fog_summary"]["worst_band"] == "clear"
    assert fastest(timed)["fog_summary"]["first_low_visibility"]["after_s"] > 2.5 * 3600  # met after it forms
    # A router that only reads conditions at departure sees clear air and drives into the fog.
    assert recommended(frozen) is fastest(frozen) and fastest(frozen)["exposure"]["value"] == 0


@pytest.mark.regional
def test_light_fog_is_a_trade_off_with_a_predictable_tipping_point():
    light = plan("D")
    check_consistency(light)
    assert recommended(light) is fastest(light)
    tipping = min(r["vs_recommended"]["break_even_fog_weight"] for r in light["routes"]
                  if r.get("vs_recommended", {}).get("break_even_fog_weight"))
    assert tipping > 1
    # Just past the break-even weight the clear road wins; just below it, the fastest still does.
    heavy = plan("D", fog_weight=tipping * 1.2)
    assert recommended(heavy) is not fastest(heavy)
    assert recommended(heavy)["exposure"]["value"] < fastest(heavy)["exposure"]["value"]
    calm = plan("D", fog_weight=tipping * 0.8)
    assert recommended(calm) is fastest(calm)
    # Denser fog at balanced weights tips it too.
    denser = plan("D", visibility=150.0)
    assert recommended(denser) is not fastest(denser)


def test_the_scenarios_fog_only_the_fastest_road_where_it_matters():
    # Measured from the clear-air routes (see pathfinding/scenarios.py): 10.1 km to the nearest alternative.
    for key in ("A", "C", "D"):
        (patch,) = SCENARIOS[key].patches
        assert (patch.lat, patch.lon) == NH44_SPOT and patch.radius_m <= 8_000
