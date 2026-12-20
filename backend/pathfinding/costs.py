"""Objectives, weights, reference scales and detour bounds.

    J(P) = w_T * T(P)/T_ref + w_D * D(P)/D_ref + w_R * R(P)/R_ref

T includes waiting before departure, D is metres, R is the evaluator's
additive exposure. J is a ranking aid, never a probability or safety score.

Reference scales. T_ref and D_ref are the fastest route's time and length.
R_ref depends on R's units:

- R in seconds of driving (the ``severity`` fog-risk formula, an evaluator
  with ``time_units``): R_ref = T_ref. Then

      J(P) * T_ref = w_T * T(P) + w_R * R(P)     (w_D = 0)

  i.e. ranking by travel time plus lambda = w_R / w_T times the fog-risk
  seconds: "a minute in fog of severity s costs as much as lambda * s extra
  minutes of driving", the same on every trip.
- any other units: R_ref = the fastest route's exposure (1 when it has none).
  This makes the exposure term relative to that route's own fog, so how much
  a given patch of fog matters depends on the trip; kept for the older indices.
"""

import math
from dataclasses import dataclass


def _check(name: str, value: float, *, positive: bool) -> None:
    if not math.isfinite(value) or value < 0 or (positive and value == 0):
        raise ValueError(f"{name} must be {'positive' if positive else 'nonnegative'} and finite")


@dataclass(frozen=True)
class ObjectiveWeights:
    time: float = 1.0
    distance: float = 0.0
    exposure: float = 0.0

    def __post_init__(self):
        for name in ("time", "distance", "exposure"):
            _check(f"weight {name}", getattr(self, name), positive=False)
        if self.time + self.distance + self.exposure == 0:
            raise ValueError("at least one weight must be positive")


@dataclass(frozen=True)
class ReferenceScales:
    time_s: float
    distance_m: float
    exposure: float  # configurable until the real exposure units are agreed

    def __post_init__(self):
        for name in ("time_s", "distance_m", "exposure"):
            _check(name, getattr(self, name), positive=True)

    @classmethod
    def from_baseline(cls, baseline: "RouteMetrics", exposure: float) -> "ReferenceScales":
        """Per-query scales from a reference route (e.g. the fastest feasible).

        Floored at 1 s and 1 m: a trip whose ends snap to almost the same
        point must not divide by zero."""
        return cls(max(baseline.total_s, 1.0), max(baseline.length_m, 1.0), exposure)


@dataclass(frozen=True)
class RouteMetrics:
    drive_s: float
    length_m: float
    exposure: float | None  # None when any part was unavailable
    exposure_status: str
    wait_s: float = 0.0

    def __post_init__(self):
        for name in ("drive_s", "length_m", "wait_s"):
            _check(name, getattr(self, name), positive=False)
        if self.exposure is not None:
            _check("exposure", self.exposure, positive=False)

    @property
    def total_s(self) -> float:
        return self.drive_s + self.wait_s


@dataclass(frozen=True)
class Objective:
    value: float | None  # None when the route cannot be ranked
    time: float
    distance: float
    exposure: float | None
    rankable: bool
    reason: str = ""


def objective(
    metrics: RouteMetrics,
    weights: ObjectiveWeights,
    scales: ReferenceScales,
    *,
    wait_weight: float = 1.0,
) -> Objective:
    """``wait_weight`` prices a second of waiting before departure relative to
    a second of driving (1: the same; default)."""
    _check("wait_weight", wait_weight, positive=False)
    time = weights.time * (metrics.drive_s + wait_weight * metrics.wait_s) / scales.time_s
    distance = weights.distance * metrics.length_m / scales.distance_m
    if metrics.exposure is None:
        if weights.exposure > 0:
            return Objective(None, time, distance, None, False,
                             f"exposure {metrics.exposure_status}")
        return Objective(time + distance, time, distance, None, True,
                         f"exposure {metrics.exposure_status}; not weighted")
    exposure = weights.exposure * metrics.exposure / scales.exposure
    return Objective(time + distance + exposure, time, distance, exposure, True)


def exposure_reference(base: RouteMetrics, explicit: float | None, exposure) -> tuple[float, str | None]:
    """R_ref for a query whose fastest route is ``base`` (see the module notes),
    and a warning when it had to fall back to 1."""
    if explicit is not None:
        return explicit, None
    if getattr(exposure, "time_units", False):
        return max(base.total_s, 1.0), None
    if base.exposure:
        return base.exposure, None
    return 1.0, "fastest route has zero or unknown exposure; exposure scale set to 1"


@dataclass(frozen=True)
class DetourBounds:
    """Limits relative to a baseline. User preferences, not safety thresholds."""

    max_extra_s: float | None = None
    max_extra_ratio: float | None = None  # 0.25 = at most 25% longer in time

    def __post_init__(self):
        for name in ("max_extra_s", "max_extra_ratio"):
            value = getattr(self, name)
            if value is not None:
                _check(name, value, positive=False)

    def limit_s(self, baseline: RouteMetrics) -> float:
        """Largest total duration allowed."""
        limits = [math.inf]
        if self.max_extra_s is not None:
            limits.append(baseline.total_s + self.max_extra_s)
        if self.max_extra_ratio is not None:
            limits.append(baseline.total_s * (1 + self.max_extra_ratio))
        return min(limits)

    def violations(self, candidate: RouteMetrics, baseline: RouteMetrics) -> list[str]:
        extra = candidate.total_s - baseline.total_s
        problems = []
        if self.max_extra_s is not None and extra > self.max_extra_s:
            problems.append(f"{extra:.0f} s extra exceeds {self.max_extra_s:.0f} s")
        if self.max_extra_ratio is not None and candidate.total_s > baseline.total_s * (1 + self.max_extra_ratio):
            problems.append(f"{extra / baseline.total_s:.0%} extra exceeds {self.max_extra_ratio:.0%}")
        return problems
