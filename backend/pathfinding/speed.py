"""Replaceable visibility-to-speed and edge traversal models."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Sequence


@dataclass(frozen=True)
class VisibilitySpeedResult:
    duration_s: float
    min_speed_kph: float
    max_speed_kph: float
    unknown_samples: int
    sample_count: int


class VisibilitySpeedModel:
    """Configurable monotonic speed reduction; parameters are estimates."""

    def __init__(self, thresholds: Sequence[tuple[float, float]] | None = None):
        self.thresholds = tuple(thresholds or (
            (200.0, 0.30), (500.0, 0.40), (1_000.0, 0.55),
            (2_000.0, 0.70), (5_000.0, 0.85), (float("inf"), 1.0),
        ))
        if not self.thresholds or any(speed <= 0 or speed > 1 for _, speed in self.thresholds):
            raise ValueError("visibility speed factors must be in (0, 1]")
        if any(a >= b for (a, _), (b, _) in zip(self.thresholds, self.thresholds[1:])):
            raise ValueError("visibility thresholds must be strictly increasing")

    def factor(self, visibility_m: float | None) -> float | None:
        if visibility_m is None or not math.isfinite(float(visibility_m)) or float(visibility_m) < 0:
            return None
        value = float(visibility_m)
        for threshold, factor in self.thresholds:
            if value < threshold:
                return factor
        return self.thresholds[-1][1]

    def effective_speed_kph(self, base_speed_kph: float, visibility_m: float | None) -> tuple[float, bool]:
        factor = self.factor(visibility_m)
        if factor is None:
            return base_speed_kph, True
        return max(1.0, base_speed_kph * factor), False

    def traverse(
        self,
        length_m: float,
        base_speed_kph: float,
        entry_time: datetime,
        sample_points: Sequence[tuple[float, float, float]],
        visibility_at: Callable[[float, float, datetime], float | None],
    ) -> VisibilitySpeedResult:
        """Traverse ordered ``(fraction, lat, lon)`` samples.

        Each interval is evaluated at its spatial midpoint and midpoint time.
        This is a bounded deterministic approximation. It does not, by itself,
        prove FIFO: a forecast that improves sharply later can still make a
        later departure arrive earlier. Callers that require FIFO must apply a
        FIFO envelope to the resulting arrival-time function.
        """
        if length_m <= 0 or base_speed_kph <= 0 or entry_time.tzinfo is None:
            raise ValueError("length, speed and timezone-aware entry_time are required")
        if len(sample_points) < 2:
            raise ValueError("at least two traversal samples are required")
        elapsed = 0.0
        speeds = []
        unknown = 0
        for left, right in zip(sample_points, sample_points[1:]):
            fraction = max(0.0, float(right[0]) - float(left[0]))
            segment_m = length_m * fraction
            lat = (float(left[1]) + float(right[1])) / 2
            lon = (float(left[2]) + float(right[2])) / 2
            estimate_time = entry_time + timedelta(seconds=elapsed)
            visibility = visibility_at(lat, lon, estimate_time)
            speed, is_unknown = self.effective_speed_kph(base_speed_kph, visibility)
            unknown += int(is_unknown)
            speeds.append(speed)
            elapsed += segment_m / (speed / 3.6)
        return VisibilitySpeedResult(elapsed, min(speeds), max(speeds), unknown, len(sample_points))
