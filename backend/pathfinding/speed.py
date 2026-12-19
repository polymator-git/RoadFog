"""Forecast visibility to speed: a replaceable, monotonic factor table."""

import math
from typing import Sequence

# (visibility below this many metres, share of the free-flow speed). Estimates
# awaiting calibration against measured speeds, not legal or safe speeds.
DEFAULT_FACTORS = ((200.0, 0.30), (500.0, 0.40), (1_000.0, 0.55), (2_000.0, 0.70), (5_000.0, 0.85),
                   (math.inf, 1.0))


class VisibilitySpeedModel:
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
