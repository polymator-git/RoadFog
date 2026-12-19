"""OpenStreetMap tagging semantics shared by every graph source."""

from typing import Mapping

import networkx as nx

from .graph import RoadGraph
from .schemas import Coordinate, EdgeId, RoadEdge, RoadNode, TurnRestriction

WAY_TAGS = (
    "highway", "oneway", "junction", "area", "name", "ref", "service", "surface",
    "maxspeed", "maxheight", "maxwidth", "maxlength", "maxweight",
    "access", "vehicle", "motor_vehicle", "motorcar", "motorcycle", "hgv", "bus",
    "access:conditional", "vehicle:conditional", "motor_vehicle:conditional",
    "motorcar:conditional", "motorcycle:conditional", "hgv:conditional",
    "bus:conditional",
)
NODE_TAGS = (
    "highway", "barrier", "access", "vehicle", "motor_vehicle", "motorcar",
    "motorcycle", "hgv", "bus",
)

# Lower rank = more important. Corridor extraction keeps roads up to a rank.
ROAD_RANKS = {
    "motorway": 0, "trunk": 1, "primary": 2, "secondary": 3, "tertiary": 4,
    "unclassified": 5, "residential": 6, "living_street": 7, "service": 7,
    "road": 7,
}
DEFAULT_RANK = 7

# Mirrors OSMnx's "drive_service" filter (ways that are never drivable roads).
EXCLUDED_HIGHWAYS = {
    "abandoned", "bridleway", "bus_guideway", "busway", "construction", "corridor",
    "cycleway", "disused", "elevator", "escalator", "escape", "footway", "no",
    "path", "pedestrian", "planned", "platform", "proposed", "raceway", "razed",
    "rest_area", "services", "steps", "track",
}
EXCLUDED_SERVICE = {"emergency_access", "parking", "parking_aisle", "private"}
RESTRICTION_KEYS = {
    "restriction": None, "restriction:motorcar": "motorcar",
    "restriction:motorcycle": "motorcycle", "restriction:hgv": "hgv",
    "restriction:bus": "bus",
}


def base_class(highway: str) -> str:
    return highway.removesuffix("_link")


def road_rank(highway: str) -> int:
    return ROAD_RANKS.get(base_class(highway), DEFAULT_RANK)


def is_drivable_way(tags: Mapping[str, str]) -> bool:
    highway = tags.get("highway")
    return (
        bool(highway)
        and highway not in EXCLUDED_HIGHWAYS
        and tags.get("area") != "yes"
        and tags.get("service") not in EXCLUDED_SERVICE
    )


def oneway_direction(tags: Mapping[str, str]) -> int | None:
    """1: forward only, -1: backward only, 0: both, None: time-varying."""
    value = tags.get("oneway", "").lower()
    if value in ("yes", "true", "1"):
        return 1
    if value in ("-1", "reverse"):
        return -1
    if value in ("reversible", "alternating"):
        return None
    if value in ("no", "false", "0"):
        return 0
    implied = tags.get("junction") in ("roundabout", "circular") or tags.get("highway") == "motorway"
    return 1 if implied else 0


def parse_restrictions(elements: list[dict]) -> tuple[list[TurnRestriction], int]:
    """Convert restriction relations (Overpass JSON shape); count unsupported ones.

    Members are dicts with ``type`` ("node"/"way"), ``ref`` and ``role``.
    """
    parsed, unsupported = [], 0
    for element in elements:
        tags = element.get("tags", {})
        values = [(RESTRICTION_KEYS[k], v) for k, v in tags.items() if k in RESTRICTION_KEYS]
        members = {"from": [], "via": [], "to": []}
        for member in element.get("members", []):
            members.get(member.get("role"), []).append(member)
        simple = (
            values
            and len(members["via"]) == 1
            and members["via"][0]["type"] == "node"
            and all(m["type"] == "way" for m in members["from"] + members["to"])
            and members["from"]
            and members["to"]
        )
        if not simple:  # via-way, conditional-only or malformed
            unsupported += 1
            continue
        excluded = frozenset(filter(None, tags.get("except", "").split(";")))
        for mode, value in values:
            kind = value.split("_", 1)[0]
            if kind not in ("no", "only"):
                unsupported += 1
                continue
            parsed.extend(
                TurnRestriction(
                    kind, source["ref"], members["via"][0]["ref"], target["ref"],
                    value, excluded, mode,
                )
                for source in members["from"]
                for target in members["to"]
            )
    return parsed, unsupported


def _clean(data: Mapping, names: tuple[str, ...]) -> dict:
    return {k: data[k] for k in names if data.get(k) not in (None, "")}


def from_osmnx(graph: nx.MultiDiGraph, restrictions=(), metadata: dict | None = None) -> RoadGraph:
    """Convert an OSMnx-style MultiDiGraph, keeping (u, v, key) identities."""
    nodes = [
        RoadNode(n, float(d["y"]), float(d["x"]), _clean(d, NODE_TAGS))
        for n, d in graph.nodes(data=True)
    ]
    by_id = {node.id: node for node in nodes}
    edges = []
    for u, v, key, data in graph.edges(keys=True, data=True):
        if "geometry" in data:
            geometry = tuple(Coordinate(y, x) for x, y in data["geometry"].coords)
        else:
            geometry = (
                Coordinate(by_id[u].lat, by_id[u].lon),
                Coordinate(by_id[v].lat, by_id[v].lon),
            )
        length = max(float(data["length"]), 0.01)  # duplicated OSM points
        osmid = data.get("osmid", [])
        highway = data.get("highway", "unclassified")
        edges.append(
            RoadEdge(
                EdgeId(u, v, key),
                length,
                geometry,
                highway[0] if isinstance(highway, list) else highway,
                tuple(osmid if isinstance(osmid, list) else [osmid]),
                _clean(data, WAY_TAGS),
            )
        )
    return RoadGraph(nodes, edges, restrictions, metadata)
