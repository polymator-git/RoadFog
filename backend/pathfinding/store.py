"""Regional road store: one SQLite file per region, built by ``ingest``.

Roads are filed by place, so that a corridor is a few runs of neighbouring
blocks on disk rather than a hundred thousand rows all over it. That is what
makes a hard disk usable, and what lets one format serve a city or a country.

Layout (SCHEMA_VERSION 2)
- The world is cut into cells of ``CELL_DEG``. Every stretch of road between
  two junctions belongs to the cell of its middle vertex.
- ``LEVELS`` file the same roads at different detail: level 0 has every road;
  higher levels have only roads up to a rank, with the stretches between
  junctions that matter at that level joined into one.
- Levels meet at cell borders. A junction between stretches of different
  cells is never joined away, at any level, so a corridor may take each cell
  from whichever level it likes and the network stays connected. The same goes
  for barriers and for the via nodes of turn restrictions.
- ``blocks``: the roads of a square of cells of one level, as compressed
  columns (``pack``/``unpack``). Ids follow a Z-order curve: neighbours in
  the country are mostly neighbours in the file.
- ``block_index``: which blocks exist and how many roads they hold.
- ``restrictions``: turn restrictions, shared by all levels. ``meta``.

Every road knows which connected piece of the region's network it is on, so
two places that no road joins are recognised without searching for a way.

Edge identities (u, v, key) are fixed at build time. A joined road has a key
of its own, so identities never clash between levels.
"""

import json
import os
import sqlite3
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

import numpy as np

from .corridor import CorridorSpec, CoverageError, GraphTooLargeError
from .geo import LocalProjection, haversine_m, haversine_m_array, in_rings, validate_coordinate
from .graph import ArrayGraph, RoadGraph, RoadTable
from .memory import collector_paused
from .schemas import Coordinate, TurnRestriction
from .storage import probe

SCHEMA_VERSION = 2
COORD_SCALE = 1e7  # geometry is stored as int32 (lat, lon) * 1e7, like OSM
CELL_DEG = 0.05
COLUMNS = 1 << 13  # cells in a row of the lattice (7200 used)
JOINED_KEYS = 1 << 20  # keys of joined roads start here


class Level(NamedTuple):
    max_rank: int  # roads up to this rank
    span: int      # cells along each side of a block


LEVELS = (Level(99, 1), Level(4, 5), Level(3, 10), Level(2, 20))

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE restrictions (
    via_node INTEGER NOT NULL,
    kind TEXT NOT NULL,
    from_way INTEGER NOT NULL,
    to_way INTEGER NOT NULL,
    turn TEXT NOT NULL,
    except_modes TEXT NOT NULL,
    mode TEXT
);
CREATE TABLE block_index (id INTEGER PRIMARY KEY, roads INTEGER NOT NULL);
CREATE TABLE blocks (id INTEGER PRIMARY KEY, data BLOB NOT NULL);
"""

STORE_WARNINGS = (
    "no live closure or traffic data",
    "conditional and via-way turn restrictions are not enforced",
)


# --- places ---

def cell_of(lat, lon) -> np.ndarray:
    """Number of the cell holding each point."""
    row = np.floor((np.asarray(lat, float) + 90.0) / CELL_DEG).astype(np.int64)
    return row * COLUMNS + np.floor((np.asarray(lon, float) + 180.0) / CELL_DEG).astype(np.int64)


def _spread(x: np.ndarray) -> np.ndarray:
    """The bits of ``x`` (up to 13) with a zero between each two."""
    x = x.astype(np.int64)
    for shift, mask in ((8, 0x00FF00FF), (4, 0x0F0F0F0F), (2, 0x33333333), (1, 0x55555555)):
        x = (x | (x << shift)) & mask
    return x


def block_of(level: int, cell: np.ndarray) -> np.ndarray:
    """Id of the block of ``level`` that holds each cell."""
    span = LEVELS[level].span
    return (level << 48) | (_spread(cell // COLUMNS // span) << 1) | _spread(cell % COLUMNS // span)


def level_for(rank: int) -> int:
    """The coarsest level with every road up to ``rank``."""
    return max(k for k, level in enumerate(LEVELS) if level.max_rank >= rank)


# --- blocks ---

class Roads(NamedTuple):
    """Columns of a block; points of all roads in turn."""

    u: np.ndarray
    v: np.ndarray
    key_forward: np.ndarray   # -1: not allowed that way
    key_backward: np.ndarray
    way: np.ndarray
    length_m: np.ndarray
    rank: np.ndarray
    road_class: np.ndarray    # number in meta "classes"
    tagset: np.ndarray        # number in the block's own list
    cell: np.ndarray
    piece: np.ndarray         # which connected part of the whole network; 0 is the largest
    sizes: np.ndarray         # points per road
    lat: np.ndarray           # * COORD_SCALE
    lon: np.ndarray


_TYPES = Roads("<i8", "<i8", "<i8", "<i8", "<i8", "<f4", "u1", "u1", "<i4", "<i4", "<i4", "<i4", "<i4", "<i4")
_STEPS = {"u", "v", "way", "cell", "lat", "lon"}  # stored as differences: neighbours are alike


def pack(roads: Roads, tagsets: list[str], node_tags: dict[int, dict]) -> bytes:
    parts = []
    for name, kind, column in zip(Roads._fields, _TYPES, roads):
        column = np.asarray(column).astype(kind)
        if name in _STEPS and len(column):
            with np.errstate(over="ignore"):
                column = np.diff(column, prepend=column.dtype.type(0)).astype(kind)
        # All first bytes, then all second bytes ...: the high ones compress to nothing.
        parts.append(column.view(np.uint8).reshape(len(column), -1).T.tobytes())
    header = json.dumps({"roads": len(roads.u), "points": len(roads.lat), "tagsets": tagsets,
                         "nodes": sorted(node_tags.items())}, separators=(",", ":")).encode()
    return zlib.compress(len(header).to_bytes(4, "little") + header + b"".join(parts), 6)


def unpack(data: bytes) -> tuple[Roads, list[str], dict[int, dict]]:
    raw = zlib.decompress(data)
    at = 4 + int.from_bytes(raw[:4], "little")
    header = json.loads(raw[4:at])
    columns = []
    for name, kind in zip(Roads._fields, _TYPES):
        count, kind = header["points" if name in ("lat", "lon") else "roads"], np.dtype(kind)
        size = count * kind.itemsize
        column = np.frombuffer(raw, np.uint8, size, at).reshape(kind.itemsize, count).T.copy().view(kind)[:, 0] \
            if count else np.zeros(0, kind)
        columns.append(np.cumsum(column, dtype=kind) if name in _STEPS else column)
        at += size
    if at != len(raw):
        raise ValueError("damaged block")
    return Roads(*columns), header["tagsets"], {int(n): tags for n, tags in header["nodes"]}


# --- files ---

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


def _meta(conn: sqlite3.Connection, path) -> dict:
    meta = {k: json.loads(v) for k, v in conn.execute("SELECT key, value FROM meta")}
    if meta.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"{path}: unsupported store schema {meta.get('schema_version')}; build it again with"
                         " python -m pathfinding.ingest")
    return meta


def read_meta(path: Path) -> dict:
    with closing(connect_readonly(path)) as conn:
        return _meta(conn, path)


class RegionalGraphProvider:
    """Cuts corridor graphs out of one regional store.

    Opens a connection per call, so one instance is safe to share.
    """

    # Candidate segments one corridor may read. 700,000 keeps a corridor graph
    # near 0.6 GB on the 2 GB task; every trip under api.MAX_TRIP_KM needs at most
    # about 460,000 at its first (narrowest) corridor, so only wider retries hit it.
    DEFAULT_MAX_SEGMENTS = int(os.environ.get("FOGROUTE_MAX_SEGMENTS", "700000"))

    def __init__(self, path: Path | str, *, max_segments: int | None = None):
        self.path = Path(path)
        self.max_segments = self.DEFAULT_MAX_SEGMENTS if max_segments is None else max_segments
        with closing(connect_readonly(self.path)) as conn:
            self.meta = _meta(conn, self.path)
            index = np.array(conn.execute("SELECT id, roads FROM block_index ORDER BY id").fetchall(), np.int64)
            self._restrictions = [
                TurnRestriction(kind, from_way, via, to_way, turn, frozenset(json.loads(excepted)), mode)
                for via, kind, from_way, to_way, turn, excepted, mode in conn.execute(
                    "SELECT via_node, kind, from_way, to_way, turn, except_modes, mode FROM restrictions")
            ]
        self._blocks, self._counts = index.reshape(-1, 2).T
        self._via = np.array([r.via_node for r in self._restrictions], np.int64)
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
        try:
            with collector_paused():
                return self._load(origin, destination, spec)
        except sqlite3.OperationalError:
            # A drive that vanished mid-query surfaces as a generic I/O error.
            probe(self.path.parent)
            raise

    def _plan_blocks(self, origin, destination, spec):
        """Cells, their ranks and levels, the stored blocks to read, and how
        many road segments those blocks hold: all from the index, no road read."""
        cells, ranks = corridor_cells(origin, destination, spec)
        # Near an end every road may matter; elsewhere only what the cell's rank asks for.
        levels = np.array([level_for(r) for r in range(LEVELS[0].max_rank + 1)])[ranks]
        detail = haversine_m_array(*_centres(cells), origin.lat, origin.lon), \
            haversine_m_array(*_centres(cells), destination.lat, destination.lon)
        levels[np.minimum(*detail) <= spec.endpoint_radius_m + _HALF_CELL_M] = 0

        wanted = np.unique(np.concatenate([block_of(k, cells[levels == k]) for k in range(len(LEVELS))]))
        place = np.searchsorted(self._blocks, wanted)
        known = place < len(self._blocks)
        known[known] = self._blocks[place[known]] == wanted[known]
        return cells, ranks, levels, wanted[known], int(self._counts[place[known]].sum())

    def candidate_segments(self, origin: Coordinate, destination: Coordinate, spec: CorridorSpec) -> int:
        """Road segments a corridor would read (an upper bound on its size),
        counted from the block index in milliseconds, before anything is loaded."""
        return self._plan_blocks(origin, destination, spec)[-1]

    def _load(self, origin, destination, spec) -> RoadGraph:
        cells, ranks, levels, blocks, total = self._plan_blocks(origin, destination, spec)
        if total > self.max_segments:
            raise GraphTooLargeError(f"{total} candidate segments exceed the cap of {self.max_segments}")

        with closing(connect_readonly(self.path)) as conn, ThreadPoolExecutor(4) as pool:
            jobs = [pool.submit(self._take, data, int(b) >> 48, cells, levels, ranks, origin, destination, spec)
                    for b in blocks.tolist()
                    for (data,) in conn.execute("SELECT data FROM blocks WHERE id = ?", (b,))]
            parts = [job.result() for job in jobs]
        return self._build(parts, spec, spec.buffer_m(haversine_m(origin, destination)))

    @staticmethod
    def _take(data, level, cells, levels, ranks, origin, destination, spec):
        """The wanted roads of one block."""
        roads, tagsets, node_tags = unpack(data)
        place = np.searchsorted(cells, roads.cell).clip(max=len(cells) - 1)
        mine = (cells[place] == roads.cell) & (levels[place] == level)
        keep = roads.rank <= ranks[place]
        last = np.cumsum(roads.sizes) - 1
        if level == 0:
            for end in (last - roads.sizes + 1, last):
                lat, lon = roads.lat[end] / COORD_SCALE, roads.lon[end] / COORD_SCALE
                for point in (origin, destination):
                    keep |= haversine_m_array(lat, lon, point.lat, point.lon) <= spec.endpoint_radius_m
        keep &= mine
        if not keep.all():
            points = np.repeat(keep, roads.sizes)
            roads = Roads(*(c[points] if name in ("lat", "lon") else c[keep]
                            for name, c in zip(Roads._fields, roads)))
        return roads, tagsets, node_tags

    def _build(self, parts, spec, buffer) -> RoadGraph:
        numbers: dict[str, int] = {}
        node_tags: dict[int, dict] = {}
        tagset = [np.zeros(0, np.int64)]
        for roads, tagsets, tags in parts:
            local = np.array([numbers.setdefault(t, len(numbers)) for t in tagsets], np.int64)
            tagset.append(local[roads.tagset] if len(roads.u) else np.zeros(0, np.int64))
            node_tags.update(tags)
        whole = Roads(*(np.concatenate([np.zeros(0, kind), *(p[0][k] for p in parts)])
                        for k, kind in enumerate(_TYPES)))
        table = RoadTable(whole.u, whole.v, whole.key_forward, whole.key_backward, whole.length_m.astype(float),
                          whole.way, whole.road_class, np.concatenate(tagset), whole.sizes.astype(np.int64),
                          np.column_stack((whole.lat, whole.lon)) / COORD_SCALE,
                          self.meta["classes"], [MappingProxyType(json.loads(t)) for t in numbers], whole.piece)
        nodes = np.unique(np.concatenate((whole.u, whole.v)))
        there = np.flatnonzero(np.isin(self._via, nodes)).tolist()
        meta = self.meta
        return ArrayGraph(table, node_tags, [self._restrictions[i] for i in there], {
            "source": meta["source"],
            "region": meta["region"],
            "osm_timestamp": meta.get("osm_timestamp"),
            "built_at": meta["built_at"],
            "restrictions_available": True,
            "unsupported_restrictions": meta["unsupported_restrictions"],
            "corridor": {**spec.as_dict(), "buffer_m": buffer, "segments": len(whole.u)},
            "warnings": STORE_WARNINGS + ("search is limited to a corridor around the straight line",),
        })


_HALF_CELL_M = CELL_DEG * 111_195 * 0.5 * 2**0.5  # at most, from the middle of a cell to its corner


def _centres(cells: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return (cells // COLUMNS + 0.5) * CELL_DEG - 90.0, (cells % COLUMNS + 0.5) * CELL_DEG - 180.0


def corridor_places(origin: Coordinate, destination: Coordinate, spec: CorridorSpec,
                    provider=None) -> tuple[np.ndarray, np.ndarray]:
    """Latitudes and longitudes spread evenly over a corridor: where its roads will be, before
    they are read. A regional ``provider`` rules out cells its index shows to have no road, such as
    those across a border: a forecast for them would be paid for and never used."""
    cells = corridor_cells(origin, destination, spec)[0]
    if isinstance(provider, RegionalGraphProvider):
        cells = cells[np.isin(block_of(0, cells), provider._blocks)]
    return _centres(cells)


def corridor_cells(origin: Coordinate, destination: Coordinate, spec: CorridorSpec) -> tuple[np.ndarray, np.ndarray]:
    """``(cells, ranks)``: the cells of a corridor, sorted, and the least
    important road rank wanted in each."""
    buffer = spec.buffer_m(haversine_m(origin, destination))
    reach = max(buffer, spec.endpoint_radius_m) + _HALF_CELL_M
    middle = Coordinate((origin.lat + destination.lat) / 2, (origin.lon + destination.lon) / 2)
    projection = LocalProjection(middle)
    highest = min(89.0, max(abs(origin.lat), abs(destination.lat)) + reach / 111_195)
    dlat, dlon = reach / 111_195, reach / (111_195 * np.cos(np.radians(highest)))
    low = cell_of(min(origin.lat, destination.lat) - dlat, min(origin.lon, destination.lon) - dlon)
    high = cell_of(max(origin.lat, destination.lat) + dlat, max(origin.lon, destination.lon) + dlon)
    rows = np.arange(low // COLUMNS, high // COLUMNS + 1)
    cells = (rows[:, None] * COLUMNS + np.arange(low % COLUMNS, high % COLUMNS + 1)).ravel()
    lat, lon = _centres(cells)
    ends = np.minimum(haversine_m_array(lat, lon, origin.lat, origin.lon),
                      haversine_m_array(lat, lon, destination.lat, destination.lon))
    inside = projection.distance_to_segment(lat, lon, origin, destination) <= buffer + _HALF_CELL_M
    inside |= ends <= spec.endpoint_radius_m + _HALF_CELL_M
    cells, ends = cells[inside], ends[inside]
    ranks = np.full(len(cells), spec.max_rank)
    for rank, within_m in spec.fade:
        ranks[ends > within_m] = np.minimum(ranks[ends > within_m], rank - 1)
    return cells, ranks
