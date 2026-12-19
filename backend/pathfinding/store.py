"""Regional road store: one SQLite file per region, built by ``ingest``.

Layout (SCHEMA_VERSION 1)
- ``segments``: one row per stretch of an OSM way between graph nodes. It
  holds u -> v geometry once; ``key_forward``/``key_backward`` give the
  multigraph keys of each permitted direction (NULL when not permitted).
- ``segment_index``: R*Tree over (lat, lon, rank), so a corridor query reads
  only the important roads along its length.
- ``tagsets``, ``tagged_nodes`` (barriers), ``restrictions``, ``meta``.

Edge identities (u, v, key) are fixed at build time, so every corridor cut
from one store agrees on them.
"""

import json
import math
import sqlite3
from contextlib import closing
from pathlib import Path
from types import MappingProxyType

import numpy as np

from .corridor import CorridorSpec, CoverageError, GraphTooLargeError
from .geo import LocalProjection, degrees_for, haversine_m, haversine_m_array, in_rings, validate_coordinate
from .graph import RoadGraph
from .memory import collector_paused
from .schemas import Coordinate, EdgeId, RoadEdge, RoadNode, TurnRestriction
from .storage import probe

SCHEMA_VERSION = 1
COORD_SCALE = 1e7  # geometry is stored as int32 (lat, lon) * 1e7, like OSM

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE tagsets (id INTEGER PRIMARY KEY, tags TEXT NOT NULL);
CREATE TABLE segments (
    id INTEGER PRIMARY KEY,
    way_id INTEGER NOT NULL,
    u INTEGER NOT NULL,
    v INTEGER NOT NULL,
    key_forward INTEGER,
    key_backward INTEGER,
    length_m REAL NOT NULL,
    rank INTEGER NOT NULL,
    road_class TEXT NOT NULL,
    tagset INTEGER NOT NULL REFERENCES tagsets(id),
    geometry BLOB NOT NULL
);
CREATE VIRTUAL TABLE segment_index USING rtree(
    id, min_lat, max_lat, min_lon, max_lon, min_rank, max_rank
);
CREATE TABLE tagged_nodes (id INTEGER PRIMARY KEY, tags TEXT NOT NULL);
CREATE TABLE restrictions (
    via_node INTEGER NOT NULL,
    kind TEXT NOT NULL,
    from_way INTEGER NOT NULL,
    to_way INTEGER NOT NULL,
    turn TEXT NOT NULL,
    except_modes TEXT NOT NULL,
    mode TEXT
);
CREATE INDEX restrictions_via ON restrictions(via_node);
"""

STORE_WARNINGS = (
    "no live closure or traffic data",
    "conditional and via-way turn restrictions are not enforced",
)


def decode_geometry(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype="<i4").reshape(-1, 2) / COORD_SCALE


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Read-only connection. The path is percent-encoded into the URI, so
    spaces, ``?``, ``#`` and ``%`` in directory names are safe.

    Raises StorageUnavailableError if the store's drive is gone or hung.
    """
    path = Path(path).absolute()
    probe(path.parent)
    if not path.is_file():
        raise FileNotFoundError(f"no store at {path}")
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)


def read_meta(path: Path) -> dict:
    with closing(connect_readonly(path)) as conn:
        meta = {k: json.loads(v) for k, v in conn.execute("SELECT key, value FROM meta")}
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported store schema {meta.get('schema_version')}")
    return meta


def _ids_param(ids) -> str:
    return json.dumps([int(i) for i in ids])


class RegionalGraphProvider:
    """Cuts corridor graphs out of one regional store.

    Opens a connection per call, so one instance is safe to share.
    """

    def __init__(self, path: Path | str, *, max_segments: int = 1_500_000):
        self.path = Path(path)
        self.meta = read_meta(self.path)
        self.max_segments = max_segments
        self.coverage = [[Coordinate(*p) for p in ring] for ring in self.meta["coverage"]]

    @property
    def region(self) -> str:
        return self.meta["region"]

    def covers(self, point: Coordinate) -> bool:
        return in_rings(point, self.coverage)

    def corridor(self, origin: Coordinate, destination: Coordinate, spec: CorridorSpec) -> RoadGraph:
        for point in (origin, destination):
            validate_coordinate(point)
            if not self.covers(point):
                raise CoverageError(f"{point} is outside region {self.region}")
        distance = haversine_m(origin, destination)
        buffer = spec.buffer_m(distance)

        try:
            with collector_paused():
                return self._load(origin, destination, spec, buffer)
        except sqlite3.OperationalError:
            # A drive that vanished mid-query surfaces as a generic I/O error.
            probe(self.path.parent)
            raise

    def _load(self, origin, destination, spec, buffer) -> RoadGraph:
        with closing(connect_readonly(self.path)) as conn:
            ids = self._candidates(conn, origin, destination, buffer, spec)
            if len(ids) > self.max_segments:
                raise GraphTooLargeError(
                    f"{len(ids)} candidate segments exceed the cap of {self.max_segments}"
                )
            rows = conn.execute(
                "SELECT id, way_id, u, v, key_forward, key_backward, length_m, rank,"
                " road_class, tagset, geometry FROM segments"
                " WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
                (_ids_param(ids),),
            ).fetchall()
            rows = self._exact_filter(rows, origin, destination, buffer, spec)

            node_ids = {r[2] for r in rows} | {r[3] for r in rows}
            tagsets = {
                i: MappingProxyType(json.loads(t))
                for i, t in conn.execute(
                    "SELECT id, tags FROM tagsets WHERE id IN (SELECT value FROM json_each(?))",
                    (_ids_param({r[9] for r in rows}),),
                )
            }
            node_tags = dict(
                conn.execute(
                    "SELECT id, tags FROM tagged_nodes WHERE id IN (SELECT value FROM json_each(?))",
                    (_ids_param(node_ids),),
                )
            )
            restrictions = [
                TurnRestriction(kind, from_way, via, to_way, turn,
                                frozenset(json.loads(excepted)), mode)
                for via, kind, from_way, to_way, turn, excepted, mode in conn.execute(
                    "SELECT via_node, kind, from_way, to_way, turn, except_modes, mode"
                    " FROM restrictions WHERE via_node IN (SELECT value FROM json_each(?))",
                    (_ids_param(node_ids),),
                )
            ]
        return self._build(rows, tagsets, node_tags, restrictions, spec, buffer)

    def _candidates(self, conn, origin, destination, buffer, spec) -> set[int]:
        """R*Tree hits: boxes along the line (important roads) and at both ends."""
        query = (
            "SELECT id FROM segment_index WHERE max_lat >= ? AND min_lat <= ?"
            " AND max_lon >= ? AND min_lon <= ? AND min_rank <= ?"
        )
        ids: set[int] = set()
        pieces = max(1, math.ceil(haversine_m(origin, destination) / buffer))
        for i in range(pieces):
            a = _lerp(origin, destination, i / pieces)
            b = _lerp(origin, destination, (i + 1) / pieces)
            dlat, dlon = degrees_for(buffer, max(abs(a.lat), abs(b.lat)))
            ids.update(r[0] for r in conn.execute(query, (
                min(a.lat, b.lat) - dlat, max(a.lat, b.lat) + dlat,
                min(a.lon, b.lon) - dlon, max(a.lon, b.lon) + dlon, spec.max_rank,
            )))
        for point in (origin, destination):
            dlat, dlon = degrees_for(spec.endpoint_radius_m, point.lat)
            ids.update(r[0] for r in conn.execute(query, (
                point.lat - dlat, point.lat + dlat, point.lon - dlon, point.lon + dlon, 99,
            )))
        return ids

    @staticmethod
    def _exact_filter(rows, origin, destination, buffer, spec):
        """Keep a segment if an end node lies inside the corridor shape."""
        if not rows:
            return rows
        ends = np.array(
            [np.frombuffer(r[10], dtype="<i4")[[0, 1, -2, -1]] for r in rows]
        ) / COORD_SCALE
        lat = ends[:, [0, 2]]
        lon = ends[:, [1, 3]]
        projection = LocalProjection(_lerp(origin, destination, 0.5))
        to_line = projection.distance_to_segment(lat, lon, origin, destination).min(axis=1)
        near_end = np.minimum(
            haversine_m_array(lat, lon, origin.lat, origin.lon).min(axis=1),
            haversine_m_array(lat, lon, destination.lat, destination.lon).min(axis=1),
        )
        ranks = np.array([r[7] for r in rows])
        keep = ((ranks <= spec.max_rank) & (to_line <= buffer)) | (near_end <= spec.endpoint_radius_m)
        return [r for r, k in zip(rows, keep) if k]

    def _build(self, rows, tagsets, node_tags, restrictions, spec, buffer) -> RoadGraph:
        nodes: dict[int, RoadNode] = {}
        edges = []
        for seg_id, way, u, v, kf, kb, length, rank, road_class, tagset, blob in rows:
            points = [Coordinate(lat, lon) for lat, lon in decode_geometry(blob).tolist()]
            for node, point in ((u, points[0]), (v, points[-1])):
                if node not in nodes:
                    tags = json.loads(node_tags[node]) if node in node_tags else {}
                    nodes[node] = RoadNode(node, point.lat, point.lon, tags)
            tags = tagsets[tagset]
            if kf is not None:
                edges.append(RoadEdge(EdgeId(u, v, kf), length, tuple(points), road_class, (way,), tags))
            if kb is not None:
                edges.append(RoadEdge(EdgeId(v, u, kb), length, tuple(points[::-1]), road_class, (way,), tags))
        meta = self.meta
        return RoadGraph(
            nodes.values(),
            edges,
            restrictions,
            {
                "source": meta["source"],
                "region": meta["region"],
                "osm_timestamp": meta.get("osm_timestamp"),
                "built_at": meta["built_at"],
                "restrictions_available": True,
                "unsupported_restrictions": meta["unsupported_restrictions"],
                "corridor": {**spec.as_dict(), "buffer_m": buffer, "segments": len(rows)},
                "warnings": STORE_WARNINGS + (
                    "search is limited to a corridor around the straight line",
                ),
            },
        )


def _lerp(a: Coordinate, b: Coordinate, t: float) -> Coordinate:
    return Coordinate(a.lat + t * (b.lat - a.lat), a.lon + t * (b.lon - a.lon))
