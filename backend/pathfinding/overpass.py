"""Small-area graphs fetched live from Overpass, cached on disk.

Use for ad-hoc areas with no regional store. Public Overpass is rate-limited
and often unavailable, so never depend on it inside an API request.
"""

import hashlib
import json
import os
import tempfile
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx
import networkx as nx

from .corridor import CorridorSpec, GraphTooLargeError
from .geo import BoundingBox, bounds_for, haversine_m
from .graph import RoadGraph
from .osm import NODE_TAGS, WAY_TAGS, from_osmnx, parse_restrictions
from .schemas import Coordinate
from .storage import cache_dir

CACHE_VERSION = 2
NETWORK_TYPE = "drive_service"
OVERPASS_URL = os.environ.get("FOGROUTE_OVERPASS_URL", "https://overpass-api.de/api")
USER_AGENT = "fogroute/0.1"


def download_graph(box: BoundingBox) -> nx.MultiDiGraph:
    """Fetch drivable ways with OSMnx.

    Simplification never merges different OSM ways (restrictions and tags stay
    exact) and never removes barrier nodes.
    """
    import osmnx as ox

    ox.settings.useful_tags_way = list(WAY_TAGS)
    ox.settings.useful_tags_node = list(NODE_TAGS)
    ox.settings.overpass_url = OVERPASS_URL
    ox.settings.http_user_agent = USER_AGENT
    ox.settings.use_cache = False  # we keep our own cache

    raw = ox.graph_from_bbox(
        (box.west, box.south, box.east, box.north),
        network_type=NETWORK_TYPE,
        simplify=False,
        retain_all=True,  # disconnected parts are handled at query time
    )
    return ox.simplification.simplify_graph(
        raw, node_attrs_include=["barrier"], edge_attrs_differ=["osmid"],
    )


def download_restrictions(box: BoundingBox) -> list[dict]:
    query = (
        "[out:json][timeout:60];"
        f'relation["type"~"^restriction"]({box.south},{box.west},{box.north},{box.east});'
        "out body;"
    )
    response = httpx.post(
        f"{OVERPASS_URL}/interpreter",
        data={"data": query},
        headers={"User-Agent": USER_AGENT},
        timeout=90,
    )
    response.raise_for_status()
    payload = response.json()
    if "remark" in payload:  # Overpass reports truncated results this way
        raise RuntimeError(f"incomplete Overpass response: {payload['remark']}")
    return payload["elements"]


def cache_key(box: BoundingBox) -> str:
    identity = {
        "version": CACHE_VERSION,
        "box": asdict(box),
        "network_type": NETWORK_TYPE,
        "way_tags": WAY_TAGS,
        "node_tags": NODE_TAGS,
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:24]


def _default_cache_dir() -> Path:
    return cache_dir() / "graphs"


def _atomic_write(path: Path, write: Callable[[Path], None]) -> None:
    handle, name = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    os.close(handle)
    temporary = Path(name)
    try:
        write(temporary)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


class OverpassGraphProvider:
    """Cached bounding-box graphs. Fetchers are injectable for offline tests.

    The corridor is approximated by one box covering the buffer, with every
    road class. Cached files never expire; delete them to refresh map data.
    """

    def __init__(
        self,
        cache_dir: Path | str | None = None,
        *,
        max_area_km2: float = 2_500.0,
        fetch_graph=download_graph,
        fetch_restrictions=download_restrictions,
    ):
        self.cache_dir = Path(cache_dir) if cache_dir else _default_cache_dir()
        self.max_area_km2 = max_area_km2
        self._fetch_graph = fetch_graph
        self._fetch_restrictions = fetch_restrictions

    def corridor(self, origin: Coordinate, destination: Coordinate, spec: CorridorSpec) -> RoadGraph:
        margin = max(spec.buffer_m(haversine_m(origin, destination)), spec.endpoint_radius_m)
        graph = self.load(bounds_for((origin, destination), margin))
        graph.metadata["corridor"] = spec.as_dict()
        return graph

    def load(self, box: BoundingBox) -> RoadGraph:
        import osmnx as ox

        if box.area_km2 > self.max_area_km2:
            raise GraphTooLargeError(
                f"{box.area_km2:.0f} km2 exceeds the {self.max_area_km2:.0f} km2 cap"
            )
        key = cache_key(box)
        graph_path = self.cache_dir / f"{key}.graphml"
        meta_path = self.cache_dir / f"{key}.json"

        if graph_path.exists() and meta_path.exists():
            graph = ox.load_graphml(graph_path)
            meta = json.loads(meta_path.read_text())
        else:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            graph = self._fetch_graph(box)
            meta = {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "restrictions": None,
            }
            _atomic_write(graph_path, lambda p: ox.save_graphml(graph, p))

        if meta["restrictions"] is None:  # retried until it succeeds
            try:
                meta["restrictions"] = self._fetch_restrictions(box)
            except (httpx.HTTPError, RuntimeError, ValueError):
                pass
            _atomic_write(meta_path, lambda p: p.write_text(json.dumps(meta)))

        warnings = [
            "no live closure or traffic data",
            "conditional and via-way turn restrictions are not enforced",
        ]
        restrictions, unsupported = [], None
        if meta["restrictions"] is None:
            warnings.append("turn restrictions unavailable; none are enforced")
        else:
            restrictions, unsupported = parse_restrictions(meta["restrictions"])

        return from_osmnx(
            graph,
            restrictions,
            {
                "source": "OpenStreetMap via Overpass",
                "fetched_at": meta["fetched_at"],
                "bounds": asdict(box),
                "restrictions_available": meta["restrictions"] is not None,
                "unsupported_restrictions": unsupported,
                "warnings": tuple(warnings),
            },
        )
