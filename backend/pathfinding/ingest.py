"""Build a regional road store from an OSM PBF extract.

    python -m pathfinding.ingest india-northern             # download, then build
    python -m pathfinding.ingest india-northern --pbf FILE  # use a local extract

Extracts are kept in ``$FOGROUTE_DATA_DIR/datasets``, stores are written to
``$FOGROUTE_DATA_DIR/stores``, and partial files live in ``preprocessing``
until they are complete (see ``pathfinding.storage``).

Graph nodes are way ends, nodes shared by several ways or repeated within one,
barriers and restriction via-nodes. Ways are split there. Level 0 of the store
keeps every such stretch; the other levels join stretches of one way where only
roads too small for that level meet (see ``store``). Every edge belongs to
exactly one OSM way.

Memory
    A country does not fit in memory as Python sees it, so what there is one of
    per way node or per node (references, coordinates) goes through files in
    ``preprocessing`` and is worked on a chunk at a time. Only what there is one
    of per way or per stretch of road stays in memory, in compact arrays: about
    1.5 GB for India. ``require_memory`` checks before starting.

Validation
    The finished file is read back in full before it is published: every block
    must decode, every level must hold exactly the roads it should by count and
    length, and, where the region asks for it, the main-road network must be in
    one piece. A store that fails is deleted, and the one in use stays.
"""

import argparse
import array
import hashlib
import json
import logging
import resource
import shutil
import sqlite3
import sys
import time
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import osmium
from scipy.sparse import coo_array
from scipy.sparse.csgraph import connected_components

from .geo import haversine_m_array, parse_poly
from .osm import NODE_TAGS, WAY_TAGS, base_class, is_drivable_way, oneway_direction, parse_restrictions, road_rank
from .regions import DEFAULT_CONFIG, load_regions
from .storage import StorageUnavailableError, data_layout, move_into_place, require_free
from .store import (COORD_SCALE, JOINED_KEYS, LEVELS, SCHEMA, SCHEMA_VERSION, Roads, block_of, cell_of, pack,
                    unpack)

log = logging.getLogger("fogroute.ingest")
WANTED_WAY_TAGS = frozenset(WAY_TAGS)
MEMBER_TYPES = {"n": "node", "w": "way", "r": "relation"}
WORK_RATIO = 5.0      # bytes of intermediate files and store per PBF byte, at most
MEMORY_BASE, MEMORY_RATIO = 2.0e9, 1.2  # bytes of memory: the marks for every node id in OSM, plus per PBF byte
CHUNK = 1 << 23       # way nodes worked on at once
WRITE_POINTS = 1 << 22  # points of blocks written at once
WORKERS = 6


class StoreValidationError(RuntimeError):
    """A finished store does not hold what it should. Never published."""


def require_memory(needed_bytes: int, what: str) -> None:
    try:
        with open("/proc/meminfo") as handle:
            free = next(int(line.split()[1]) * 1024 for line in handle if line.startswith("MemAvailable"))
    except (OSError, StopIteration):
        return  # not Linux: cannot tell
    if free < needed_bytes:
        raise MemoryError(f"{what} needs about {needed_bytes / 1e9:.1f} GB of memory, only {free / 1e9:.1f} GB available")


# --- reading the extract ---

def _scan_ways(pbf: Path, work: Path):
    """Pass 1: drivable ways and restriction relations. Way nodes go to ``refs``."""
    ids, starts = array.array("q"), array.array("q", [0])
    dirs, ranks, classes_of = array.array("b"), array.array("b"), array.array("b")
    tagset_of = array.array("i")
    refs = array.array("q")
    tagsets: dict[str, int] = {}
    classes: dict[str, int] = {}
    relations, dropped = [], Counter()
    wanted = osmium.IdTracker()
    count = 0

    processor = (
        osmium.FileProcessor(str(pbf), osmium.osm.WAY | osmium.osm.RELATION)
        .with_filter(osmium.filter.KeyFilter("highway").enable_for(osmium.osm.WAY))
        .with_filter(osmium.filter.TagFilter(("type", "restriction")).enable_for(osmium.osm.RELATION))
    )
    with open(work / "refs", "wb") as out:
        for obj in processor:
            if obj.is_relation():
                relations.append({
                    "tags": {t.k: t.v for t in obj.tags},
                    "members": [
                        {"type": MEMBER_TYPES[m.type], "ref": m.ref, "role": m.role}
                        for m in obj.members
                    ],
                })
                continue
            tags = {t.k: t.v for t in obj.tags if t.k in WANTED_WAY_TAGS}
            if not is_drivable_way(tags):
                dropped["not drivable"] += 1
                continue
            direction = oneway_direction(tags)
            if direction is None:
                dropped["time-varying oneway"] += 1
                continue
            nodes = [n.ref for n in obj.nodes]
            if any(map(int.__eq__, nodes, nodes[1:])):  # drop repeated consecutive refs
                nodes = [n for n, before in zip(nodes, [None, *nodes]) if n != before]
            if len(nodes) < 2:
                dropped["fewer than two nodes"] += 1
                continue
            wanted.add_references(obj)
            count += len(nodes)
            ids.append(obj.id)
            dirs.append(direction)
            tagset_of.append(tagsets.setdefault(json.dumps(tags, sort_keys=True), len(tagsets)))
            ranks.append(road_rank(tags["highway"]))
            classes_of.append(classes.setdefault(base_class(tags["highway"]), len(classes)))
            starts.append(count)
            refs.extend(nodes)
            if len(refs) >= CHUNK:
                refs.tofile(out)
                del refs[:]
        refs.tofile(out)
    return {
        "ids": np.frombuffer(ids, np.int64),
        "dirs": np.frombuffer(dirs, np.int8),
        "tagsets": np.frombuffer(tagset_of, np.int32),
        "ranks": np.frombuffer(ranks, np.int8),
        "classes": np.frombuffer(classes_of, np.int8),
        "starts": np.frombuffer(starts, np.int64),
        "tagset_names": list(tagsets),
        "class_names": list(classes),
        "relations": relations,
        "dropped": dropped,
        "wanted": wanted,
    }


def _scan_nodes(pbf: Path, wanted, work: Path) -> dict[int, dict]:
    """Pass 2: ids and places of the wanted nodes, in id order, to ``node_ids`` and
    ``node_at``. Returns the tags of barrier nodes."""
    ids, places = array.array("q"), array.array("i")
    tagged: dict[int, dict] = {}
    before, ordered = -(1 << 62), True
    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        wanted.id_filter().enable_for(osmium.osm.NODE))
    with open(work / "node_ids", "wb") as id_file, open(work / "node_at", "wb") as at_file:
        for node in processor:
            location = node.location
            if not location.valid():
                continue
            ordered = ordered and node.id > before
            before = node.id
            ids.append(before)
            places.append(location.y)
            places.append(location.x)
            if "barrier" in node.tags:
                tagged[before] = {t.k: t.v for t in node.tags if t.k in NODE_TAGS}
            if len(ids) >= CHUNK:
                ids.tofile(id_file)
                places.tofile(at_file)
                del ids[:], places[:]
        ids.tofile(id_file)
        places.tofile(at_file)
    if not ordered:  # PBF extracts are sorted; hand-written files may not be
        known, at = np.fromfile(work / "node_ids", np.int64), np.fromfile(work / "node_at", np.int32).reshape(-1, 2)
        known, first = np.unique(known, return_index=True)
        known.tofile(work / "node_ids")
        at[first].tofile(work / "node_at")
    return tagged


def _mapped(path: Path, kind, columns: int = 0) -> np.ndarray:
    """A file as a read-only array that the system may drop from memory again."""
    if not path.stat().st_size:
        return np.zeros((0, columns) if columns else 0, kind)
    data = np.memmap(path, kind, "r")
    return data.reshape(-1, columns) if columns else data


def _gather(source: np.ndarray, index: np.ndarray) -> np.ndarray:
    """``source[index]``, reading the file behind it from start to end."""
    order = np.argsort(index, kind="stable")
    out = np.empty((len(index), *source.shape[1:]), source.dtype)
    out[order] = source[index[order]]
    return out


def _way_chunks(starts: np.ndarray, limit: int):
    """Ranges of ways with about ``limit`` nodes together."""
    at, ways = 0, len(starts) - 1
    while at < ways:
        stop = max(at + 1, int(np.searchsorted(starts, starts[at] + limit, side="right")) - 1)
        yield at, min(stop, ways)
        at = min(stop, ways)


def _number_refs(starts: np.ndarray, work: Path) -> np.ndarray:
    """Write the node number of every way node to ``places``; returns which ways are complete."""
    refs, node_ids = _mapped(work / "refs", np.int64), _mapped(work / "node_ids", np.int64)
    complete = np.ones(len(starts) - 1, bool)
    with open(work / "places", "wb") as out:
        for a, b in _way_chunks(starts, CHUNK):
            chunk = np.array(refs[starts[a]:starts[b]])
            order = np.argsort(chunk)
            ordered = chunk[order]
            place = np.searchsorted(node_ids, ordered).clip(max=max(0, len(node_ids) - 1))
            there = node_ids[place] == ordered if len(node_ids) else np.zeros(len(ordered), bool)
            places = np.empty(len(chunk), np.int32)
            places[order] = np.where(there, place, -1)
            complete[a:b] = np.minimum.reduceat(places, starts[a:b] - starts[a]) >= 0
            places.tofile(out)
    return complete


def _split_points(starts: np.ndarray, complete: np.ndarray, special: np.ndarray, work: Path) -> np.ndarray:
    """Per node number, whether ways are split there."""
    places = _mapped(work / "places", np.int32)
    count = len(_mapped(work / "node_ids", np.int64))
    used, split = np.zeros(count, bool), np.zeros(count, bool)
    for a, b in _way_chunks(starts, CHUNK):
        chunk = np.sort(places[starts[a]:starts[b]][np.repeat(complete[a:b], np.diff(starts[a:b + 1]))])
        split[chunk[1:][chunk[1:] == chunk[:-1]]] = True  # met twice in this chunk
        split[chunk[used[chunk]]] = True                  # or before it
        used[chunk] = True
    split[special] = True
    return split & used


# --- stretches of road ---

def _cut_ways(ways, complete: np.ndarray, split: np.ndarray, work: Path) -> dict[str, np.ndarray]:
    """One row per stretch between split points. Coordinates go to ``coords``, ways in turn."""
    places, node_at = _mapped(work / "places", np.int32), _mapped(work / "node_at", np.int32, 2)
    starts = ways["starts"]
    rows: dict[str, list] = {k: [] for k in ("way", "start", "points", "u", "v", "length", "cell")}
    written = 0
    with open(work / "coords", "wb") as out:
        for a, b in _way_chunks(starts, CHUNK):
            sizes = np.diff(starts[a:b + 1])
            keep = complete[a:b]
            place = places[starts[a]:starts[b]][np.repeat(keep, sizes)]
            if not len(place):
                continue
            way_of = np.repeat(np.arange(a, b, dtype=np.int32)[keep], sizes[keep])
            at = _gather(node_at, place)
            at.tofile(out)

            first = np.ones(len(place), bool)
            first[1:] = way_of[1:] != way_of[:-1]
            cut = split[place] | first
            cut[:-1] |= first[1:]
            cut[-1] = True
            cuts = np.flatnonzero(cut)
            same_way = way_of[cuts[:-1]] == way_of[cuts[1:]]
            begin, end = cuts[:-1][same_way], cuts[1:][same_way]

            lat, lon = at[:, 0] / COORD_SCALE, at[:, 1] / COORD_SCALE
            step = haversine_m_array(lat[:-1], lon[:-1], lat[1:], lon[1:])
            step[first[1:]] = 0.0
            so_far = np.concatenate(([0.0], np.cumsum(step)))
            middle = (begin + end) // 2
            for name, values, kind in (
                ("way", way_of[begin], np.int32), ("start", begin + written, np.int64),
                ("points", end - begin + 1, np.int32), ("u", place[begin], np.int32), ("v", place[end], np.int32),
                ("length", np.maximum(so_far[end] - so_far[begin], 0.01), np.float32),
                ("cell", cell_of(lat[middle], lon[middle]), np.int32),
            ):
                rows[name].append(np.asarray(values, kind))
            written += len(place)
    out: dict[str, np.ndarray] = {}
    for name in list(rows):
        parts = rows.pop(name)
        out[name] = np.concatenate(parts) if parts else np.zeros(0, np.int32)
    return out


def _edge_keys(seg, dirs: np.ndarray, nodes: int) -> tuple[np.ndarray, np.ndarray]:
    """Multigraph keys: rank among the stretches with the same directed ends; -1 where not allowed."""
    there, back = dirs >= 0, dirs <= 0
    forward, backward = np.where(there, 0, -1).astype(np.int32), np.where(back, 0, -1).astype(np.int32)
    pair = np.minimum(seg["u"], seg["v"]).astype(np.int64) * nodes + np.maximum(seg["u"], seg["v"])
    ordered = np.sort(pair)
    repeated = np.unique(ordered[1:][ordered[1:] == ordered[:-1]])
    place = np.searchsorted(repeated, pair).clip(max=max(0, len(repeated) - 1))
    shared = repeated[place] == pair if len(repeated) else np.zeros(len(pair), bool)
    rows = np.flatnonzero(shared | (seg["u"] == seg["v"]))
    u, v = seg["u"][rows], seg["v"][rows]
    f, b = np.flatnonzero(there[rows]), np.flatnonzero(back[rows])
    d_u, d_v = np.concatenate((u[f], v[b])), np.concatenate((v[f], u[b]))
    d_row, d_back = np.concatenate((rows[f], rows[b])), np.repeat([False, True], (len(f), len(b)))
    order = np.lexsort((d_back, d_row, d_v, d_u))
    d_u, d_v, d_row, d_back = d_u[order], d_v[order], d_row[order], d_back[order]
    fresh = np.ones(len(order), bool)
    fresh[1:] = (d_u[1:] != d_u[:-1]) | (d_v[1:] != d_v[:-1])
    number = np.arange(len(order))
    key = number - np.maximum.accumulate(np.where(fresh, number, 0)) if len(order) else number
    forward[d_row[~d_back]] = key[~d_back]
    backward[d_row[d_back]] = key[d_back]
    return forward, backward


def _pieces(seg) -> np.ndarray:
    """Per stretch, the connected part of the network it is on, largest first. One-ways,
    barriers and bans count as open: different parts have no road at all between them."""
    nodes = np.unique(np.concatenate((seg["u"], seg["v"])))
    u, v = (np.searchsorted(nodes, seg[end]).astype(np.int32) for end in ("u", "v"))
    count, label = connected_components(
        coo_array((np.ones(len(u), np.int8), (u, v)), shape=(len(nodes), len(nodes))), directed=False)
    label = label[u]
    order = np.argsort(-np.bincount(label, seg["length"], minlength=count), kind="stable")
    number = np.empty(count, np.int32)
    number[order] = np.arange(count, dtype=np.int32)
    return number[label]


def _joined(seg, ranks: np.ndarray, special: np.ndarray) -> list[tuple[np.ndarray, np.ndarray]]:
    """Per level, the first and last stretch of every road it holds.

    Two stretches that follow each other on one way become one where no other
    road of the level meets them, unless the level has to meet others there: at
    a cell border, a barrier or a restricted turn."""
    everything = np.arange(len(ranks))
    out = [(everything, everything)]
    largest = max(level.max_rank for level in LEVELS[1:])
    some = np.flatnonzero(ranks <= largest)
    nodes = np.unique(np.concatenate((seg["u"][some], seg["v"][some])))
    low, high = np.full(len(nodes), np.iinfo(np.int32).max, np.int32), np.full(len(nodes), -1, np.int32)
    for a in range(0, len(ranks), CHUNK):  # every road that ends there, however small
        for end in ("u", "v"):
            node = seg[end][a:a + CHUNK]
            place = np.searchsorted(nodes, node).clip(max=max(0, len(nodes) - 1))
            there = nodes[place] == node if len(nodes) else np.zeros(len(node), bool)
            cell = seg["cell"][a:a + CHUNK][there]
            np.minimum.at(low, place[there], cell)
            np.maximum.at(high, place[there], cell)
    may = (low == high) & ~np.isin(nodes, special)
    for level in LEVELS[1:]:
        rows = some[ranks[some] <= level.max_rank]
        u, v = np.searchsorted(nodes, seg["u"][rows]), np.searchsorted(nodes, seg["v"][rows])
        roads = np.bincount(u, minlength=len(nodes)) + np.bincount(v, minlength=len(nodes))
        goes_on = np.zeros(len(rows), bool)  # joined to the one before
        goes_on[1:] = ((rows[1:] == rows[:-1] + 1) & (seg["way"][rows[1:]] == seg["way"][rows[:-1]])
                       & (u[1:] == v[:-1]) & (roads[u[1:]] == 2) & may[u[1:]])
        first = np.flatnonzero(~goes_on)
        last = np.append(first[1:], len(rows)) - 1 if len(first) else first
        out.append((rows[first], rows[last]))
    return out


# --- writing ---

def _write_blocks(conn, level: int, first: np.ndarray, last: np.ndarray, seg, ways, keys, tagged, work: Path) -> None:
    node_ids, coords = _mapped(work / "node_ids", np.int64), _mapped(work / "coords", np.int32, 2)
    tagged_ids = np.array(sorted(tagged), np.int64)
    names = ways["tagset_names"]
    block = block_of(level, seg["cell"][first])
    order = np.argsort(block, kind="stable")
    first, last, block = first[order], last[order], block[order]
    begin = seg["start"][first]
    sizes = seg["start"][last] + seg["points"][last] - begin
    total = np.concatenate(([0], np.cumsum(seg["length"].astype(float)))) if level else None

    def batches():
        edges = np.flatnonzero(np.diff(block, prepend=-1, append=-1))  # where blocks start, and the end
        run = np.concatenate(([0], np.cumsum(sizes)))
        at = 0
        while at < len(edges) - 1:
            stop = max(at + 1, int(np.searchsorted(run[edges], run[edges[at]] + WRITE_POINTS, side="right")) - 1)
            yield edges[at:stop + 1]
            at = stop

    def encode(r: slice, points: slice, batch):
        local, tagset = np.unique(batch["tagset"][r], return_inverse=True)
        u, v = batch["u"][r], batch["v"][r]
        marked = tagged_ids[np.isin(tagged_ids, np.concatenate((u, v)), assume_unique=False)] \
            if batch["marked"] else ()
        roads = Roads(u, v, batch["forward"][r], batch["backward"][r], batch["way"][r], batch["length"][r],
                      batch["rank"][r], batch["class"][r], tagset, batch["cell"][r], batch["piece"][r], batch["sizes"][r],
                      batch["at"][points, 0], batch["at"][points, 1])
        return pack(roads, [names[t] for t in local.tolist()], {n: tagged[n] for n in marked.tolist()}
                    if len(marked) else {})

    with ThreadPoolExecutor(WORKERS) as pool:
        for edges in batches():
            rows = slice(edges[0], edges[-1])
            f, la, n = first[rows], last[rows], sizes[rows]
            way = seg["way"][f]
            offsets = np.concatenate(([0], np.cumsum(n)))
            index = np.repeat(begin[rows] - offsets[:-1], n) + np.arange(offsets[-1])
            joined = la > f
            forward, backward = keys[0][f].astype(np.int64), keys[1][f].astype(np.int64)
            forward[joined & (forward >= 0)] = JOINED_KEYS + 2 * f[joined & (forward >= 0)]
            backward[joined & (backward >= 0)] = JOINED_KEYS + 2 * f[joined & (backward >= 0)] + 1
            u, v = _gather(node_ids, seg["u"][f]), _gather(node_ids, seg["v"][la])
            batch = {
                "u": u, "v": v, "forward": forward, "backward": backward, "way": ways["ids"][way],
                "length": total[la + 1] - total[f] if level else seg["length"][f],
                "rank": ways["ranks"][way], "class": ways["classes"][way], "tagset": ways["tagsets"][way],
                "cell": seg["cell"][f], "piece": seg["piece"][f], "sizes": n, "at": _gather(coords, index),
                "marked": bool(len(tagged_ids)) and bool(np.isin(tagged_ids, np.concatenate((u, v))).any()),
            }
            local = (edges - edges[0]).tolist()
            jobs = [pool.submit(encode, slice(a, b), slice(offsets[a], offsets[b]), batch)
                    for a, b in zip(local, local[1:])]
            ids = block[edges[:-1]].tolist()
            conn.executemany("INSERT INTO block_index VALUES (?, ?)",
                             ((i, b - a) for i, a, b in zip(ids, local, local[1:])))
            conn.executemany("INSERT INTO blocks VALUES (?, ?)", ((i, job.result()) for i, job in zip(ids, jobs)))


def build_store(
    pbf: Path,
    out: Path,
    *,
    region: str,
    coverage_rings=None,
    source: str = "OpenStreetMap",
    work_dir: Path | None = None,
    min_connected: float = 0.0,
) -> dict:
    """Build ``out`` from ``pbf``. Returns the stored metadata.

    The store is written in ``work_dir`` (default: next to ``out``), read back
    and checked, and only then moved into place. ``min_connected``: least share
    of the main-road network, by length, that must be in one piece.
    """
    started = time.monotonic()
    out.parent.mkdir(parents=True, exist_ok=True)
    work_dir = work_dir or out.parent
    size = pbf.stat().st_size
    require_free(work_dir, int(size * WORK_RATIO), f"building {out.name}")
    require_memory(int(MEMORY_BASE + size * MEMORY_RATIO) if size > 1e8 else 0, f"building {out.name}")
    work = work_dir / (out.name + ".building")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir()
    try:
        return _build(pbf, out, work, region, coverage_rings, source, min_connected, started)
    finally:
        # Here, where no array maps these files any more: some file systems keep them until then.
        shutil.rmtree(work, ignore_errors=True)


def _build(pbf, out, work, region, coverage_rings, source, min_connected, started) -> dict:
    def report(message: str, *values) -> None:
        log.info(message + " (%.0f s, peak memory %.1f GB)", *values, time.monotonic() - started,
                 resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024 / 1e9)

    ways = _scan_ways(pbf, work)
    starts = ways["starts"]
    report("ways: %d drivable with %d nodes", len(ways["ids"]), starts[-1])
    if not len(ways["ids"]):
        raise ValueError(f"{pbf}: no drivable ways")
    restrictions, unsupported = parse_restrictions(ways.pop("relations"))
    tagged = _scan_nodes(pbf, ways.pop("wanted"), work)
    node_ids = _mapped(work / "node_ids", np.int64)
    report("nodes: %d places", len(node_ids))

    complete = _number_refs(starts, work)
    marks = np.array(sorted(set(tagged) | {r.via_node for r in restrictions}), np.int64)
    place = np.searchsorted(node_ids, marks).clip(max=max(0, len(node_ids) - 1))
    special = place[node_ids[place] == marks] if len(node_ids) else place[:0]
    split = _split_points(starts, complete, special, work)
    seg = _cut_ways(ways, complete, split, work)
    del split
    for name in ("refs", "places"):
        (work / name).unlink()
    n_seg = len(seg["way"])
    if not n_seg:
        raise ValueError(f"{pbf}: no complete ways")
    ranks, dirs = ways["ranks"][seg["way"]], ways["dirs"][seg["way"]]
    keys = _edge_keys(seg, dirs, len(node_ids))
    report("roads: %d stretches", n_seg)
    seg["piece"] = _pieces(seg)
    report("network: %d separate pieces", int(seg["piece"].max()) + 1)
    levels = _joined(seg, ranks, special)
    report("levels: %s roads", " / ".join(str(len(first)) for first, _ in levels))

    used = np.zeros(len(node_ids), bool)
    used[seg["u"]] = used[seg["v"]] = True
    tagged = {n: tagged[n] for n in marks[np.isin(marks, node_ids[special[used[special]]])].tolist() if n in tagged}
    node_at = _mapped(work / "node_at", np.int32, 2)
    south, west = node_at.min(axis=0) / COORD_SCALE
    north, east = node_at.max(axis=0) / COORD_SCALE
    rings = coverage_rings or [[(south, west), (south, east), (north, east), (north, west)]]
    corners = np.array([p for ring in rings for p in ring], float)
    box_low, box_high = np.maximum(corners.min(axis=0), (south, west)), np.minimum(corners.max(axis=0), (north, east))
    spans = (box_high - box_low) * 111.195
    kept_restrictions = [r for r in restrictions
                         if used[p := min(int(np.searchsorted(node_ids, r.via_node)), len(node_ids) - 1)]
                         and node_ids[p] == r.via_node]
    meta = {
        "schema_version": SCHEMA_VERSION,
        "region": region,
        "source": source,
        "source_file": pbf.name,
        "source_sha256": _sha256(pbf),
        "osm_timestamp": _osm_timestamp(pbf),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "coverage": [[[float(x) for x in p] for p in ring] for ring in rings],
        "area_km2": round(float(spans[0] * spans[1] * np.cos(np.radians((box_low[0] + box_high[0]) / 2))), 1),
        "classes": ways["class_names"],
        "counts": {
            "ways": int(complete.sum()), "segments": n_seg,
            "directed_edges": int((dirs >= 0).sum() + (dirs <= 0).sum()),
            "nodes": int(used.sum()), "barrier_nodes": len(tagged), "restrictions": len(kept_restrictions),
            "levels": [len(first) for first, _ in levels], "pieces": int(seg["piece"].max()) + 1,
        },
        "unsupported_restrictions": unsupported,
        "dropped_ways": {**ways["dropped"], "missing nodes": int((~complete).sum())},
    }
    del used

    temporary = work / out.name
    with closing(sqlite3.connect(temporary)) as conn:
        conn.executescript("PRAGMA page_size=32768; PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        conn.executemany(
            "INSERT INTO restrictions VALUES (?, ?, ?, ?, ?, ?, ?)",
            ((r.via_node, r.kind, r.from_way, r.to_way, r.turn, json.dumps(sorted(r.except_modes)), r.mode)
             for r in kept_restrictions))
        for level, (first, last) in enumerate(levels):
            _write_blocks(conn, level, first, last, seg, ways, keys, tagged, work)
            report("level %d written", level)
        expected = _expected(seg, ranks, levels)
        del seg, ranks, dirs, keys, levels
        meta["validation"] = validate_blocks(conn, expected, min_connected=min_connected)
        conn.executemany("INSERT INTO meta VALUES (?, ?)", ((k, json.dumps(v)) for k, v in meta.items()))
        conn.commit()
    report("checked: %s", json.dumps(meta["validation"]))
    move_into_place(temporary, out)
    report("wrote %s", out)
    return meta


# --- checking ---

def _expected(seg, ranks, levels) -> list[tuple[int, np.ndarray]]:
    """Per level: roads, and metres per rank."""
    metres = np.bincount(ranks, seg["length"], minlength=8)
    return [(len(first), np.where(np.arange(len(metres)) <= level.max_rank, metres, 0.0))
            for level, (first, _) in zip(LEVELS, levels)]


def validate_blocks(conn, expected, *, min_connected: float = 0.0) -> dict:
    """Read every block back and compare with what went in; see the module notes."""
    if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
        raise StoreValidationError("the database file is damaged")
    shares = {}
    for level, (count, metres) in enumerate(expected):
        roads, found, ends = 0, np.zeros(len(metres)), []
        low, high = level << 48, (level + 1) << 48
        for block, data in conn.execute("SELECT id, data FROM blocks WHERE id >= ? AND id < ? ORDER BY id", (low, high)):
            try:
                part = unpack(data)[0]
            except (ValueError, KeyError, zlib.error) as error:
                raise StoreValidationError(f"block {block} does not decode") from error
            if (part.sizes < 2).any() or part.sizes.sum() != len(part.lat) or not (part.length_m > 0).all() \
                    or (part.rank > LEVELS[level].max_rank).any() or (block_of(level, part.cell.astype(np.int64)) != block).any() \
                    or ((part.key_forward < 0) & (part.key_backward < 0)).any():
                raise StoreValidationError(f"block {block} holds impossible roads")
            roads += len(part.u)
            found += np.bincount(part.rank, part.length_m, minlength=len(metres))
            if level == 1:
                ends.append((part.u, part.v, part.length_m))
        if roads != count or not np.allclose(found, metres, rtol=1e-4, atol=1.0):
            raise StoreValidationError(f"level {level} holds {roads} roads and {found.sum():.0f} m,"
                                       f" expected {count} and {metres.sum():.0f} m")
        if ends:
            u, v, length = (np.concatenate(c) for c in zip(*ends))
            nodes, at = np.unique(np.concatenate((u, v)), return_inverse=True)
            pieces, label = connected_components(
                coo_array((np.ones(len(u), np.int8), (at[:len(u)], at[len(u):])), shape=(len(nodes), len(nodes))),
                directed=False)
            shares["main_network_connected"] = round(float(
                np.bincount(label[at[:len(u)]], length, minlength=pieces).max() / length.sum()), 4)
    connected = shares.get("main_network_connected", 0.0 if min_connected else 1.0)
    if connected < min_connected:
        raise StoreValidationError(f"only {connected:.1%} of the main-road network is in one piece")
    return {"roads_per_level": [count for count, _ in expected],
            "main_road_km": round(float(expected[1][1].sum()) / 1000), **shares}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _osm_timestamp(pbf: Path) -> str | None:
    reader = osmium.io.Reader(str(pbf), osmium.osm.NOTHING)
    try:
        return reader.header().get("osmosis_replication_timestamp") or None
    finally:
        reader.close()


def _download(url: str, target: Path, work_dir: Path) -> None:
    partial = work_dir / (target.name + ".part")
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
            response.raise_for_status()
            size = int(response.headers.get("content-length") or 0)
            if size:
                require_free(work_dir, int(size * 1.05), f"downloading {target.name}")
            with open(partial, "wb") as handle:
                for chunk in response.iter_bytes(1 << 20):
                    handle.write(chunk)
        if size and partial.stat().st_size != size:
            raise OSError(f"{url}: got {partial.stat().st_size} bytes, expected {size}")
        move_into_place(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("region")
    parser.add_argument("--pbf", type=Path, help="local extract (skips download)")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    config = load_regions(args.config)[args.region]
    try:
        layout = data_layout(args.data_dir).prepare()
    except StorageUnavailableError as error:
        log.error("%s", error)
        return 2
    log.info("data directory: %s", layout.root)
    pbf = args.pbf
    if pbf is None:
        pbf = layout.datasets / Path(config.source_url).name
        if not pbf.exists():
            log.info("downloading %s", config.source_url)
            _download(config.source_url, pbf, layout.preprocessing)
    rings = None
    if config.poly_url:
        poly = layout.datasets / Path(config.poly_url).name
        if not poly.exists():
            _download(config.poly_url, poly, layout.preprocessing)
        rings = [[(p.lat, p.lon) for p in ring] for ring in parse_poly(poly.read_text())]
    meta = build_store(pbf, layout.store(args.region), region=args.region, coverage_rings=rings,
                       source=f"OpenStreetMap ({config.source_url})", work_dir=layout.preprocessing,
                       min_connected=config.min_connected)
    print(json.dumps({k: meta[k] for k in ("counts", "dropped_ways", "unsupported_restrictions", "osm_timestamp", "validation")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
