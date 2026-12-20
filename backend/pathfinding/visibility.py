"""One visibility scale for routing, the map and explanations.

Bands follow the India Meteorological Department's fog categories, which
start at the WMO definition of fog (horizontal visibility below 1 km):

    band         visibility        IMD term          map colour
    clear        1000 m or more    no fog            green
    shallow      500 - 999 m       shallow fog       yellow
    moderate     200 - 499 m       moderate fog      orange
    dense        50 - 199 m        dense fog         red
    very_dense   below 50 m        very dense fog    dark red

Fog risk
    ``severity(v)`` is the fog-risk cost of one second of driving at
    visibility ``v``, in *equivalent seconds of driving*: severity 1.5 means a
    minute driven at that visibility is priced like 1.5 extra minutes behind
    the wheel. It is 0 at 1 km and beyond (no fog), rises through the bands
    and is capped below 50 m:

        v (m)       1000   500    200    50
        severity    0      0.25   1.0    3.0

    linear in log(v) between those anchors. These anchors are a stated
    policy, not a calibrated accident rate: each IMD category step roughly
    triples the penalty, so a stretch of dense fog outweighs a much longer
    stretch of haze. The route objective multiplies this by the user's fog
    weight (``costs``), so the trade-off is always "minutes of driving
    against minutes-equivalent of fog risk".

The station model's classifier gives only P(visibility < 1 km within 30
minutes), not how dense. Its evidence is priced as ``p x severity`` at the
middle of the shallow band (700 m): fog is likely, density unknown, assume
the least band of fog. That is a deliberate lower bound.
"""

import math
from typing import NamedTuple


class Band(NamedTuple):
    id: str
    label: str
    below_m: float      # visibility below this belongs to the band (or a denser one)
    colour: str         # map colour, also used by the frontend


# From clear to the densest. A visibility belongs to the last band whose
# ``below_m`` it is under.
BANDS = (
    Band("clear", "Good visibility", math.inf, "#2e9e48"),
    Band("shallow", "Shallow fog", 1_000.0, "#f2c230"),
    Band("moderate", "Moderate fog", 500.0, "#f08a24"),
    Band("dense", "Dense fog", 200.0, "#d7301f"),
    Band("very_dense", "Very dense fog", 50.0, "#7f0000"),
)
LOW_VISIBILITY_M = 1_000.0  # WMO fog; time below this is "time in low visibility"

# (visibility m, severity) anchors, by falling visibility.
SEVERITY_ANCHORS = ((1_000.0, 0.0), (500.0, 0.25), (200.0, 1.0), (50.0, 3.0))
MAX_SEVERITY = SEVERITY_ANCHORS[-1][1]
STATION_FOG_VISIBILITY_M = 700.0
# The probability from which the station model's fog is shown as likely (the
# shallow band): it cannot tell shallow from dense fog.
STATION_FOG_LIKELY = 0.5


def band(visibility_m: float | None) -> Band | None:
    """The band for a visibility; ``None`` when unknown."""
    if visibility_m is None or not math.isfinite(visibility_m) or visibility_m < 0:
        return None
    found = BANDS[0]
    for b in BANDS[1:]:
        if visibility_m < b.below_m:
            found = b
    return found


def severity(visibility_m: float | None) -> float | None:
    """Fog-risk seconds per second driven at this visibility; ``None`` when unknown."""
    if visibility_m is None or not math.isfinite(visibility_m) or visibility_m < 0:
        return None
    if visibility_m >= SEVERITY_ANCHORS[0][0]:
        return 0.0
    if visibility_m <= SEVERITY_ANCHORS[-1][0]:
        return MAX_SEVERITY
    for (v_hi, s_lo), (v_lo, s_hi) in zip(SEVERITY_ANCHORS, SEVERITY_ANCHORS[1:]):
        if v_lo <= visibility_m <= v_hi:
            share = math.log(v_hi / visibility_m) / math.log(v_hi / v_lo)
            return s_lo + share * (s_hi - s_lo)
    return MAX_SEVERITY  # unreachable


def fog_probability_severity(probability: float | None) -> float | None:
    """Severity for a classifier's P(visibility < 1 km), density unknown."""
    if probability is None or not math.isfinite(probability):
        return None
    return min(1.0, max(0.0, probability)) * severity(STATION_FOG_VISIBILITY_M)


def describe() -> dict:
    """The scale as data, for the API and the map legend."""
    return {
        "standard": "India Meteorological Department fog categories (fog: visibility below 1 km, WMO)",
        "low_visibility_m": LOW_VISIBILITY_M,
        "bands": [{"id": b.id, "label": b.label, "colour": b.colour,
                   "min_m": None if i + 1 == len(BANDS) else BANDS[i + 1].below_m,
                   "max_m": None if math.isinf(b.below_m) else b.below_m}
                  for i, b in enumerate(BANDS)],
        "severity_anchors": [{"visibility_m": v, "severity": s} for v, s in SEVERITY_ANCHORS],
        "severity_units": "equivalent seconds of driving per second driven",
    }
