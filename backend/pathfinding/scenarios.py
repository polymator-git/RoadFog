"""Simulated fog scenarios for demonstrating route decisions.

Everything here is SIMULATED. A scenario is a fixed trip plus fog patches
(centre, radius, visibility, and when the patch is there, in hours after
departure). ``ScenarioFogProvider`` answers forecast queries with the patch
visibility, or clear air (20 km) outside every patch, so the demonstration
goes through the real engine end to end: the same severity formula
(``pathfinding.visibility``), the same objective (``costs``), the same
time-dependent A* and the same response. Only the weather is scripted.

The model is registered as ``demo_scenario`` and is always flagged synthetic:
responses carry ``synthetic_exposure: true``, the SYNTHETIC warning and a
``scenario`` block saying it is a simulation. It is allowed even when
``FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE`` is off, because it can never be
mistaken for a forecast: the request must name a scenario, and the trip and
fog are the scenario's, not the user's.

Patch positions were measured once from the clear-air routes of the trip
(see the notes above ``SCENARIOS`` and ``docs/fog-routing.md``) and are fixed
here, so every run is reproducible.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Sequence

from .forecast import FogPrediction, PredictionQuery
from .geo import haversine_m
from .schemas import Coordinate

CLEAR_M = 20_000.0
SOURCE = "simulated-scenario"
MODEL_NAME = "demo_scenario"
COVERAGE_H = 30.0
SLOT_S = 900.0


@dataclass(frozen=True)
class Patch:
    lat: float
    lon: float
    radius_m: float
    visibility_m: float
    from_h: float = 0.0           # hours after departure the patch appears
    to_h: float = COVERAGE_H      # ... and is gone
    label: str = ""

    def covers(self, point: Coordinate, hours: float) -> bool:
        return self.from_h <= hours < self.to_h and haversine_m(Coordinate(self.lat, self.lon), point) <= self.radius_m


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    question: str
    expectation: str
    origin: tuple[float, float]
    destination: tuple[float, float]
    origin_name: str
    destination_name: str
    patches: tuple[Patch, ...]
    adjustable: str = ""          # what ``visibility_m`` overrides, in words
    notes: tuple[str, ...] = field(default_factory=tuple)


class ScenarioFogProvider:
    """Answers with the densest patch over a point at a time; clear air elsewhere."""

    synthetic = True
    source = SOURCE

    def __init__(self, patches: Sequence[Patch], departure: datetime, *, snapshot: bool = False):
        self.patches, self.departure, self.snapshot = tuple(patches), departure, snapshot

    def coverage(self) -> tuple[datetime, datetime]:
        return self.departure - timedelta(hours=1), self.departure + timedelta(hours=COVERAGE_H)

    def visibility(self, point: Coordinate, when: datetime) -> float:
        # A snapshot sees the fog as it is at departure, wherever the vehicle is later.
        hours = 0.0 if self.snapshot else (when - self.departure).total_seconds() / 3600
        found = [p.visibility_m for p in self.patches if p.covers(point, hours)]
        return min(found, default=CLEAR_M)

    def least_visibility_m(self) -> float:
        """No point at any time is foggier than this (see VisibilityTravelTime)."""
        return min((p.visibility_m for p in self.patches), default=CLEAR_M)

    def predict_batch(self, queries: Sequence[PredictionQuery]) -> list[FogPrediction]:
        return [FogPrediction(q.time, SOURCE, visibility_m=self.visibility(Coordinate(q.lat, q.lon), q.time),
                              coverage="forecast") for q in queries]


# --- the scenarios ---------------------------------------------------------
# Delhi (Connaught Place) to Chandigarh (Sector 17). In clear air the engine
# offers three routes (northern-zone store, OSM 2026-12-17):
#   r0 fastest   NH44 (Grand Trunk Road) all the way, 252 km, about 4 h 19 min
#   r1 +26 min   leaves NH44 at Karnal for the Trans-Haryana Expressway and the
#                Hisar-Ambala road, rejoining at Ambala
#   r2 +17 min   NH44 to km 183, then Madhya Marg
# All three share NH44 up to Karnal. The one stretch of r0 far from BOTH
# alternatives is around km 199, between Shahabad and Ambala: the point below is
# 10.1 km from the nearest road of r1 or r2, so a 7 km patch there fogs only
# the fastest road. Leaving at 06:00, r0 reaches it at about 09:20.
DELHI = (28.6315, 77.2167)
CHANDIGARH = (30.741, 76.7822)
NH44_SPOT = (30.333772, 76.834904)
SPOT_RADIUS_M = 7_000.0
WHERE = "on NH44 between Shahabad and Ambala"

SCENARIOS: dict[str, Scenario] = {s.id: s for s in (
    Scenario(
        "A", "Dense fog on the fastest road",
        "The fastest road (NH44) passes through dense fog between Shahabad and Ambala; the other roads stay clear "
        "but take longer.",
        "A clear road should win when the fog it avoids is worth more than its extra driving time.",
        DELHI, CHANDIGARH, "Delhi", "Chandigarh",
        (Patch(*NH44_SPOT, SPOT_RADIUS_M, 80.0, label=f"Dense fog (80 m) {WHERE}"),),
        adjustable="visibility inside the fog patch"),
    Scenario(
        "B", "The same fog on every road",
        "Moderate fog covers the whole region evenly, so every road meets the same visibility.",
        "The fastest road should win: fog cannot be avoided, so a longer road only means more time in it.",
        DELHI, CHANDIGARH, "Delhi", "Chandigarh",
        (Patch(29.7, 77.0, 200_000, 300.0, label="Moderate fog (300 m) over the whole region"),),
        adjustable="visibility everywhere"),
    Scenario(
        "C", "Clear at departure, dense fog by the time you get there",
        "Every road is clear when you leave, but dense fog forms between Shahabad and Ambala 2 h 30 min later, "
        "before a driver on the fastest road reaches it (about 3 h 20 min in).",
        "FogRoute prices each road at the time the vehicle reaches it, so it should avoid the fog that will be "
        "there. The snapshot comparison freezes the fog as it is at departure, as a router that only reads "
        "current conditions would, and shows the choice that would make.",
        DELHI, CHANDIGARH, "Delhi", "Chandigarh",
        (Patch(*NH44_SPOT, SPOT_RADIUS_M, 60.0, from_h=2.5, to_h=8.0,
               label=f"Dense fog (60 m) {WHERE}, from 2 h 30 min after departure"),),
        adjustable="visibility of the fog that forms later"),
    Scenario(
        "D", "Light fog: is the detour worth it?",
        "The fastest road has only shallow fog (600 m) between Shahabad and Ambala; the other roads are clear "
        "but take 17 minutes or more longer.",
        "With balanced weights the fastest road should stay ahead: a little haze is not worth a long detour. A "
        "higher fog weight, or denser fog, changes the answer at a point the cost breakdown predicts.",
        DELHI, CHANDIGARH, "Delhi", "Chandigarh",
        (Patch(*NH44_SPOT, SPOT_RADIUS_M, 600.0, label=f"Shallow fog (600 m) {WHERE}"),),
        adjustable="visibility inside the fog patch"),
)}


def scenario_patches(scenario: Scenario, visibility_m: float | None) -> tuple[Patch, ...]:
    """The scenario's patches, with every patch's visibility replaced when asked."""
    if visibility_m is None:
        return scenario.patches
    if not math.isfinite(visibility_m) or visibility_m <= 0:
        raise ValueError("scenario visibility must be a positive number of metres")
    return tuple(replace(p, visibility_m=visibility_m) for p in scenario.patches)


def describe(scenario: Scenario, patches: Sequence[Patch], departure: datetime, snapshot: bool) -> dict:
    return {
        "id": scenario.id, "title": scenario.title, "question": scenario.question,
        "expectation": scenario.expectation, "simulated": True, "snapshot": snapshot,
        "label": "SIMULATED fog scenario: not a weather forecast",
        "origin": {"name": scenario.origin_name, "lat": scenario.origin[0], "lon": scenario.origin[1]},
        "destination": {"name": scenario.destination_name, "lat": scenario.destination[0],
                        "lon": scenario.destination[1]},
        "adjustable": scenario.adjustable,
        "patches": [{"lat": p.lat, "lon": p.lon, "radius_m": p.radius_m, "visibility_m": p.visibility_m,
                     "from": (departure + timedelta(hours=p.from_h)).astimezone(timezone.utc).isoformat(),
                     "to": (departure + timedelta(hours=p.to_h)).astimezone(timezone.utc).isoformat(),
                     "label": p.label} for p in patches],
    }


def catalogue() -> list[dict]:
    return [{"id": s.id, "title": s.title, "question": s.question, "expectation": s.expectation,
             "origin": s.origin_name, "destination": s.destination_name, "adjustable": s.adjustable,
             "origin_point": {"lat": s.origin[0], "lon": s.origin[1]},
             "destination_point": {"lat": s.destination[0], "lon": s.destination[1]},
             "snapshot_comparison": s.id == "C",
             "default_visibility_m": min(p.visibility_m for p in s.patches)} for s in SCENARIOS.values()]


def register_demo_scenarios() -> None:
    """Register ``demo_scenario``: the scenario's simulated fog through the real
    severity formula, priced on the travel-time scale like the live models."""
    from fastapi import HTTPException

    from .api import register_exposure_model
    from .environment import SEVERITY_UNITS, severity_risk_seconds
    from .prediction import PredictionExposureEvaluator

    def factory(spec, start):
        scenario = SCENARIOS.get(spec.scenario or "")
        if scenario is None:
            raise HTTPException(422, {"code": "invalid_request",
                                      "message": f"name a scenario: one of {sorted(SCENARIOS)}"})
        try:
            patches = scenario_patches(scenario, spec.scenario_visibility_m)
        except ValueError as error:
            raise HTTPException(422, {"code": "invalid_request", "message": str(error)}) from error
        provider = ScenarioFogProvider(patches, start, snapshot=spec.scenario_snapshot)
        evaluator = PredictionExposureEvaluator(
            provider, exposure_of=severity_risk_seconds, units=SEVERITY_UNITS, linear=True, spacing_m=500.0,
            cell_deg=0.02, slot_s=SLOT_S, block_cells=4, block_slots=4)
        evaluator.time_units = True
        evaluator.suggested_resolution_s = SLOT_S / 6
        evaluator.scenario = scenario
        evaluator.scenario_info = describe(scenario, patches, start, spec.scenario_snapshot)
        return evaluator

    from .travel_time import speed_hook_from_env

    # The simulated fog slows traffic exactly as a forecast's would.
    register_exposure_model(MODEL_NAME, factory, synthetic=True, travel_time=speed_hook_from_env())
