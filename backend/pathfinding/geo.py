"""Geographic helpers. Nothing here is specific to any country or region."""

import math
from dataclasses import dataclass
from typing import Sequence

import numpy as np

from .schemas import Coordinate

EARTH_RADIUS_M = 6_371_000.0
METRES_PER_DEGREE = math.pi * EARTH_RADIUS_M / 180


def haversine_m(a: Coordinate, b: Coordinate) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a.lat, a.lon, b.lat, b.lon))
    h = (
        math.sin((lat2 - lat1) / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    )
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(h))


def haversine_m_array(lat1, lon1, lat2, lon2) -> np.ndarray:
    lat1, lon1, lat2, lon2 = (np.radians(np.asarray(x, dtype=float)) for x in (lat1, lon1, lat2, lon2))
    h = np.sin((lat2 - lat1) / 2) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_M * np.arcsin(np.sqrt(np.clip(h, 0, 1)))


def validate_coordinate(c: Coordinate) -> None:
    if not (math.isfinite(c.lat) and math.isfinite(c.lon)):
        raise ValueError(f"invalid coordinate: {c}")
    if not (-90 <= c.lat <= 90 and -180 <= c.lon <= 180):
        raise ValueError(f"invalid coordinate: {c}")


@dataclass(frozen=True)
class BoundingBox:
    south: float
    west: float
    north: float
    east: float

    @property
    def area_km2(self) -> float:
        mid = math.radians((self.south + self.north) / 2)
        height = (self.north - self.south) * METRES_PER_DEGREE
        width = (self.east - self.west) * METRES_PER_DEGREE * math.cos(mid)
        return height * width / 1e6

    def contains(self, c: Coordinate) -> bool:
        return self.south <= c.lat <= self.north and self.west <= c.lon <= self.east


def degrees_for(margin_m: float, latitude: float) -> tuple[float, float]:
    """(lat, lon) degree spans covering ``margin_m`` at ``latitude``."""
    lat = margin_m / METRES_PER_DEGREE
    return lat, lat / max(math.cos(math.radians(min(abs(latitude) + lat, 89.0))), 0.01)


def bounds_for(points: Sequence[Coordinate], margin_m: float) -> BoundingBox:
    """Box around points. Antimeridian crossings are not supported."""
    for p in points:
        validate_coordinate(p)
    widest = max(abs(p.lat) for p in points)
    dlat, dlon = degrees_for(margin_m, widest)
    return BoundingBox(
        round(min(p.lat for p in points) - dlat, 5),
        round(min(p.lon for p in points) - dlon, 5),
        round(max(p.lat for p in points) + dlat, 5),
        round(max(p.lon for p in points) + dlon, 5),
    )


class LocalProjection:
    """Equirectangular metres around a reference latitude.

    Distortion grows with north-south extent (about 1% per 100 km at Indian
    latitudes), acceptable for search-space buffers, not for measurement.
    """

    def __init__(self, origin: Coordinate):
        self.origin = origin
        self.kx = METRES_PER_DEGREE * math.cos(math.radians(origin.lat))

    def xy(self, lat, lon) -> tuple[np.ndarray, np.ndarray]:
        return (
            (np.asarray(lon, dtype=float) - self.origin.lon) * self.kx,
            (np.asarray(lat, dtype=float) - self.origin.lat) * METRES_PER_DEGREE,
        )

    def distance_to_segment(self, lat, lon, a: Coordinate, b: Coordinate) -> np.ndarray:
        px, py = self.xy(lat, lon)
        ax, ay = self.xy(a.lat, a.lon)
        bx, by = self.xy(b.lat, b.lon)
        dx, dy = bx - ax, by - ay
        squared = dx * dx + dy * dy
        t = 0.0 if squared == 0 else np.clip(((px - ax) * dx + (py - ay) * dy) / squared, 0, 1)
        return np.hypot(px - (ax + t * dx), py - (ay + t * dy))


def parse_poly(text: str) -> list[list[Coordinate]]:
    """Parse an Osmosis ``.poly`` file into rings (holes included as rings)."""
    rings, current = [], None
    lines = [line.strip() for line in text.splitlines()]
    for line in lines[1:]:  # first line is the polygon name
        if not line:
            continue
        if line == "END":
            if current is None:
                break
            rings.append(current)
            current = None
        elif current is None:
            current = []
        else:
            lon, lat = map(float, line.split()[:2])
            current.append(Coordinate(lat, lon))
    return [ring for ring in rings if len(ring) >= 3]


def in_rings(point: Coordinate, rings: Sequence[Sequence[Coordinate]]) -> bool:
    """Even-odd point-in-polygon; holes listed as rings are handled naturally."""
    inside = False
    for ring in rings:
        for i in range(len(ring)):
            a, b = ring[i], ring[i - 1]
            if (a.lat > point.lat) != (b.lat > point.lat):
                cross = a.lon + (point.lat - a.lat) * (b.lon - a.lon) / (b.lat - a.lat)
                if point.lon < cross:
                    inside = not inside
    return inside


def edge_profile(geometry: Sequence[Coordinate]) -> np.ndarray:
    """Cumulative distance (m) at each geometry vertex, starting at 0."""
    lat = [p.lat for p in geometry]
    lon = [p.lon for p in geometry]
    steps = haversine_m_array(lat[:-1], lon[:-1], lat[1:], lon[1:])
    return np.concatenate(([0.0], np.cumsum(steps)))


def point_at(geometry: Sequence[Coordinate], profile: np.ndarray, fraction: float) -> Coordinate:
    """Point at ``fraction`` of the geometric length (linear between vertices)."""
    total = profile[-1]
    if total <= 0:
        return geometry[0]
    target = min(max(fraction, 0.0), 1.0) * total
    i = int(np.searchsorted(profile, target, side="right")) - 1
    i = min(max(i, 0), len(geometry) - 2)
    span = profile[i + 1] - profile[i]
    t = 0.0 if span <= 0 else (target - profile[i]) / span
    a, b = geometry[i], geometry[i + 1]
    return Coordinate(a.lat + t * (b.lat - a.lat), a.lon + t * (b.lon - a.lon))


def sub_geometry(geometry: Sequence[Coordinate], start: float, end: float) -> list[Coordinate]:
    """The part of a polyline between two length fractions (``start <= end``)."""
    profile = edge_profile(geometry)
    total = profile[-1]
    points = [point_at(geometry, profile, start)]
    for vertex, along in zip(geometry, profile):
        if total > 0 and start * total < along < end * total:
            points.append(vertex)
    points.append(point_at(geometry, profile, end))
    return points
