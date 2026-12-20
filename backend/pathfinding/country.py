"""Whether a point is in India.

Used only to explain a refusal: a point outside India is a different problem
(FogRoute plans drives in India) from a point in India that this server has no
road map for yet. Routing itself is decided by the regional stores' own
coverage, never by this boundary.

``india.poly`` is Geofabrik's boundary for its India extract (derived from
OpenStreetMap, © OpenStreetMap contributors, ODbL). It is drawn slightly
outside the border, so a point a few kilometres beyond it may count as India.
"""

from functools import lru_cache
from pathlib import Path

from .geo import Coordinate, in_rings, parse_poly

BOUNDARY = Path(__file__).with_name("india.poly")


@lru_cache(maxsize=1)
def _rings() -> tuple[tuple[Coordinate, ...], ...]:
    return tuple(tuple(ring) for ring in parse_poly(BOUNDARY.read_text()))


def in_india(point: Coordinate) -> bool:
    """True inside the boundary. If the boundary file is missing, assume India
    rather than tell someone their town is abroad."""
    try:
        rings = _rings()
    except OSError:
        return True
    return in_rings(point, rings)
