"""Forecast visibility to driving speed.

Two models share one interface, so travel times, the forecast-aware A* bound
and chain hops treat them alike. Each turns a visibility into a *limit*
(cached per forecast cell and time slot), and a limit and a road's free-flow
speed into a speed:

``limit(visibility_m)``
    ``None`` when the visibility is unknown; the caller then uses ``NEUTRAL``.
``speed(free_mps, limit)``
    never above ``free_mps``: free flow stays a lower bound on time for A*.
``inverse(limit)``
    a number that falls as the limit allows more speed; lower bounds keep the
    least ``inverse`` over a window of time and cells.
``slowness(free_mps, inverse)``
    ``free_mps / speed``, the most it can be when the best limit has that
    ``inverse``, for roads (or chains of roads) of average free-flow speed
    ``free_mps``; works on numpy arrays.

``SightDistanceSpeedModel`` is the default. It is a design assumption, not a
measurement of how people drive in Indian fog; see ``docs/fog-routing.md``.
"""

import math
import os
from typing import Sequence

import numpy as np

G = 9.81

# (visibility below this many metres, share of the free-flow speed). Arbitrary
# estimates kept for comparison (``FOGROUTE_VISIBILITY_SPEEDS=table``).
DEFAULT_FACTORS = ((200.0, 0.30), (500.0, 0.40), (1_000.0, 0.55), (2_000.0, 0.70), (5_000.0, 0.85),
                   (math.inf, 1.0))


class VisibilitySpeedModel:
    """A fixed share of the free-flow speed per visibility band (step table)."""

    kind = "factor_table"
    NEUTRAL = 1.0

    def __init__(self, thresholds: Sequence[tuple[float, float]] | None = None):
        self.thresholds = tuple(thresholds or DEFAULT_FACTORS)
        limits = [limit for limit, _ in self.thresholds]
        factors = [factor for _, factor in self.thresholds]
        if any(not 0 < factor <= 1 for factor in factors):
            raise ValueError("visibility speed factors must be in (0, 1]")
        if any(a >= b for a, b in zip(limits, limits[1:])):
            raise ValueError("visibility thresholds must be strictly increasing")
        if any(a > b for a, b in zip(factors, factors[1:])):
            raise ValueError("speed factors must not fall as visibility rises")

    def factor(self, visibility_m: float | None) -> float | None:
        """Share of the free-flow speed, or ``None`` when visibility is unknown."""
        if visibility_m is None or not math.isfinite(visibility_m) or visibility_m < 0:
            return None
        for limit, factor in self.thresholds:
            if visibility_m < limit:
                return factor
        return self.thresholds[-1][1]

    limit = factor

    @staticmethod
    def speed(free_mps: float, limit: float) -> float:
        return free_mps * limit

    @staticmethod
    def inverse(limit: float) -> float:
        return 1.0 / limit

    @staticmethod
    def slowness(free_mps, inverse):
        return inverse + 0.0 * free_mps

    def describe(self) -> dict:
        return {"model": self.kind, "factors": [[limit, factor] for limit, factor in self.thresholds]}


class SightDistanceSpeedModel:
    """Speed capped so that a driver can stop within the forecast visibility.

    Stopping sight distance (IRC:73 and IRC:66 design practice) is
    ``d = v t + v^2 / (2 a)``: the distance covered during the perception and
    reaction time ``t``, then while braking at ``a = f g``. The cap is the
    ``v`` for which ``d`` equals the visibility::

        v_cap = a (sqrt(t^2 + 2 d / a) - t)

    and the speed on a road is ``min(free-flow speed, v_cap)``. It is
    continuous in visibility, has no bands to tune, and treats roads by their
    own speed: a 30 km/h road is not slowed until visibility is about 31 m,
    an 80 km/h highway from about 125 m.

    Defaults: ``t = 2.5 s`` and ``f = 0.35``, the IRC design values for
    perception-reaction time and longitudinal friction at highway speeds; a
    floor of 10 km/h so that very dense fog still moves. These are design
    parameters for a prudent speed, not measured Indian driving behaviour:
    studies of fog driving find that many drivers go faster than their sight
    distance allows. Forecast visibility is meteorological visibility in
    daylight terms; headlight range at night is not modelled.
    """

    kind = "stopping_sight_distance"
    NEUTRAL = math.inf

    def __init__(self, reaction_s: float = 2.5, friction: float = 0.35, min_kph: float = 10.0):
        if not (reaction_s >= 0 and 0 < friction <= 1 and min_kph > 0):
            raise ValueError("need reaction_s >= 0, 0 < friction <= 1 and min_kph > 0")
        self.reaction_s, self.friction, self.min_kph = reaction_s, friction, min_kph
        self.deceleration = friction * G
        self.floor_mps = min_kph / 3.6

    @classmethod
    def from_env(cls) -> "SightDistanceSpeedModel":
        def number(name: str, default: float) -> float:
            raw = os.environ.get(name, "").strip()
            return float(raw) if raw else default
        return cls(number("FOGROUTE_FOG_REACTION_S", 2.5), number("FOGROUTE_FOG_FRICTION", 0.35),
                   number("FOGROUTE_FOG_MIN_KPH", 10.0))

    def cap_mps(self, visibility_m: float) -> float:
        """The speed whose stopping sight distance equals ``visibility_m``."""
        a, t = self.deceleration, self.reaction_s
        v = a * (math.sqrt(t * t + 2.0 * max(visibility_m, 0.0) / a) - t)
        return max(v, self.floor_mps)

    def stopping_distance_m(self, speed_mps: float) -> float:
        return speed_mps * self.reaction_s + speed_mps * speed_mps / (2.0 * self.deceleration)

    def limit(self, visibility_m: float | None) -> float | None:
        if visibility_m is None or not math.isfinite(visibility_m) or visibility_m < 0:
            return None
        return self.cap_mps(visibility_m)

    @staticmethod
    def speed(free_mps: float, limit: float) -> float:
        return free_mps if free_mps <= limit else limit

    @staticmethod
    def inverse(limit: float) -> float:
        return 1.0 / limit  # 0 for no cap

    @staticmethod
    def slowness(free_mps, inverse):
        return np.maximum(1.0, free_mps * inverse)

    def describe(self) -> dict:
        return {"model": self.kind, "reaction_s": self.reaction_s, "friction": self.friction,
                "min_kph": self.min_kph}


def speed_model_from_env():
    """``FOGROUTE_VISIBILITY_SPEEDS``: ``sight`` (default), ``table``, or off
    (``0``, ``off``, ...). ``None`` means free-flow speeds in fog."""
    value = os.environ.get("FOGROUTE_VISIBILITY_SPEEDS", "").strip().lower()
    if value in ("0", "false", "no", "off", "none"):
        return None
    if value == "table":
        return VisibilitySpeedModel()
    if value in ("", "1", "true", "yes", "on", "sight"):
        return SightDistanceSpeedModel.from_env()
    raise ValueError("FOGROUTE_VISIBILITY_SPEEDS must be sight, table or off")


def risk_basis_from_env() -> str:
    """``FOGROUTE_FOG_RISK_BASIS``: ``distance`` (default) or ``time``; see
    ``VisibilityTravelTime.risk_basis``."""
    value = os.environ.get("FOGROUTE_FOG_RISK_BASIS", "").strip().lower() or "distance"
    if value not in ("distance", "time"):
        raise ValueError("FOGROUTE_FOG_RISK_BASIS must be distance or time")
    return value
