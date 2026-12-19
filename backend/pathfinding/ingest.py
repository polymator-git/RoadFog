"""Build a regional road store from an OSM PBF extract.

    python -m pathfinding.ingest india-northern             # download, then build
    python -m pathfinding.ingest india-northern --pbf FILE  # use a local extract

Extracts are kept in ``$FOGROUTE_DATA_DIR/datasets``, stores are written to
``$FOGROUTE_DATA_DIR/stores``, and partial files live in ``preprocessing``
until they are complete (see ``pathfinding.storage``).

Graph nodes are way ends, nodes shared by several ways or repeated within one,
barriers and restriction via-nodes. Ways are split there and never merged,
so every edge belongs to exactly one OSM way.
"""

import argparse
import array
import hashlib
import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import osmium

from .geo import haversine_m_array, parse_poly
from .osm import NODE_TAGS, WAY_TAGS, base_class, is_drivable_way, oneway_direction, parse_restrictions, road_rank
from .regions import DEFAULT_CONFIG, load_regions
from .storage import StorageUnavailableError, data_layout, move_into_place, require_free
from .store import COORD_SCALE, SCHEMA, SCHEMA_VERSION

log = logging.getLogger("fogroute.ingest")
WANTED_WAY_TAGS = frozenset(WAY_TAGS)
MEMBER_TYPES = {"n": "node", "w": "way", "r": "relation"}
STORE_SIZE_RATIO = 3.5  # store bytes per PBF byte (India Northern Zone: 769 MB / 226 MB = 3.4)


def _scan_ways(pbf: Path):
    """Pass 1: drivable ways (refs and tags) and restriction relations."""
    way_ids, way_dirs, way_tagsets, way_ranks, way_classes = (array.array("q") for _ in range(5))
    refs, offsets = array.array("q"), array.array("q", [0])
    tagsets: dict[str, int] = {}
    classes: dict[str, int] = {}
    relations, dropped = [], Counter()

    processor = (
        osmium.FileProcessor(str(pbf), osmium.osm.WAY | osmium.osm.RELATION)
        .with_filter(osmium.filter.KeyFilter("highway").enable_for(osmium.osm.WAY))
        .with_filter(osmium.filter.TagFilter(("type", "restriction")).enable_for(osmium.osm.RELATION))
    )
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
        nodes = []
        for n in obj.nodes:
            if not nodes or nodes[-1] != n.ref:  # drop repeated consecutive refs
                nodes.append(n.ref)
        if len(nodes) < 2:
            dropped["fewer than two nodes"] += 1
            continue
        key = json.dumps(tags, sort_keys=True)
        way_ids.append(obj.id)
        way_dirs.append(direction)
        way_tagsets.append(tagsets.setdefault(key, len(tagsets)))
        way_ranks.append(road_rank(tags["highway"]))
        way_classes.append(classes.setdefault(base_class(tags["highway"]), len(classes)))
        refs.extend(nodes)
        offsets.append(len(refs))
    return {
        "way_ids": np.frombuffer(way_ids, dtype=np.int64),
        "dirs": np.frombuffer(way_dirs, dtype=np.int64),
        "tagsets": np.frombuffer(way_tagsets, dtype=np.int64),
        "ranks": np.frombuffer(way_ranks, dtype=np.int64),
        "classes": np.frombuffer(way_classes, dtype=np.int64),
        "refs": np.frombuffer(refs, dtype=np.int64),
        "offsets": np.frombuffer(offsets, dtype=np.int64),
        "tagset_names": list(tagsets),
        "class_names": list(classes),
        "relations": relations,
        "dropped": dropped,
    }


def _scan_nodes(pbf: Path, wanted: np.ndarray):
    """Pass 2: locations of the wanted nodes and tags of barrier nodes."""
    ids, lats, lons = array.array("q"), array.array("i"), array.array("i")
    tagged = {}
    processor = osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(
        osmium.filter.IdFilter(wanted).enable_for(osmium.osm.NODE)
    )
    for node in processor:
        location = node.location
        if not location.valid():
            continue
        ids.append(node.id)
        lats.append(location.y)
        lons.append(location.x)
        if "barrier" in node.tags:
            tagged[node.id] = {t.k: t.v for t in node.tags if t.k in NODE_TAGS}
    ids = np.frombuffer(ids, dtype=np.int64)
    order = np.argsort(ids, kind="stable")
    return (
        ids[order],
        np.frombuffer(lats, dtype=np.int32)[order],
        np.frombuffer(lons, dtype=np.int32)[order],
        tagged,
    )


def _drop_incomplete_ways(ways, node_ids):
    """Remove ways that reference nodes absent from the extract."""
    refs, offsets = ways["refs"], ways["offsets"]
    lengths = np.diff(offsets)
    pos = np.searchsorted(node_ids, refs).clip(max=len(node_ids) - 1)
    present = node_ids[pos] == refs
    way_of_ref = np.repeat(np.arange(len(lengths)), lengths)
    complete = np.ones(len(lengths), dtype=bool)
    complete[way_of_ref[~present]] = False
    keep_ref = complete[way_of_ref]
    new_lengths = lengths[complete]
    filtered = {k: ways[k][complete] for k in ("way_ids", "dirs", "tagsets", "ranks", "classes")}
    filtered["refs"] = refs[keep_ref]
    filtered["offsets"] = np.concatenate(([0], np.cumsum(new_lengths)))
    return filtered, int((~complete).sum())


def build_store(
    pbf: Path,
    out: Path,
    *,
    region: str,
    coverage_rings=None,
    source: str = "OpenStreetMap",
    work_dir: Path | None = None,
) -> dict:
    """Build ``out`` from ``pbf``. Returns the stored metadata.

    The store is written in ``work_dir`` (default: next to ``out``) and moved
    into place only when complete.
    """
    started = time.monotonic()
    ways = _scan_ways(pbf)
    log.info("pass 1: %d drivable ways, %d refs (%.0fs)", len(ways["way_ids"]), len(ways["refs"]), time.monotonic() - started)
    if not len(ways["way_ids"]):
        raise ValueError(f"{pbf}: no drivable ways")

    restrictions, unsupported = parse_restrictions(ways["relations"])
    wanted = np.unique(ways["refs"])
    node_ids, node_lat, node_lon, tagged = _scan_nodes(pbf, wanted)
    log.info("pass 2: %d node locations (%.0fs)", len(node_ids), time.monotonic() - started)

    core, incomplete = _drop_incomplete_ways(ways, node_ids)
    refs, offsets = core["refs"], core["offsets"]
    n_ways = len(core["way_ids"])
    lengths = np.diff(offsets)
    way_of_ref = np.repeat(np.arange(n_ways), lengths)
    idx = np.searchsorted(node_ids, refs)
    lat_i, lon_i = node_lat[idx], node_lon[idx]

    # Split points.
    unique, counts = np.unique(refs, return_counts=True)
    shared = unique[counts > 1]
    special = np.array(
        sorted(set(tagged) | {r.via_node for r in restrictions}), dtype=np.int64
    )
    split = np.isin(refs, shared) | np.isin(refs, special)
    split[offsets[:-1]] = True
    split[offsets[1:] - 1] = True
    starts_all = np.flatnonzero(split)
    same_way = way_of_ref[starts_all[:-1]] == way_of_ref[starts_all[1:]]
    seg_a, seg_b = starts_all[:-1][same_way], starts_all[1:][same_way]
    seg_way = way_of_ref[seg_a]

    # Lengths from consecutive-vertex distances within ways.
    lat_f, lon_f = lat_i / COORD_SCALE, lon_i / COORD_SCALE
    step = haversine_m_array(lat_f[:-1], lon_f[:-1], lat_f[1:], lon_f[1:])
    step[way_of_ref[:-1] != way_of_ref[1:]] = 0.0
    cumulative = np.concatenate(([0.0], np.cumsum(step)))
    seg_length = np.maximum(cumulative[seg_b] - cumulative[seg_a], 0.01)

    # Bounding boxes via reduceat over [a, b + 1).
    bounds_idx = np.column_stack((seg_a, seg_b + 1)).ravel()
    pad_lat, pad_lon = np.append(lat_i, 0), np.append(lon_i, 0)
    min_lat = np.minimum.reduceat(pad_lat, bounds_idx)[::2] / COORD_SCALE
    max_lat = np.maximum.reduceat(pad_lat, bounds_idx)[::2] / COORD_SCALE
    min_lon = np.minimum.reduceat(pad_lon, bounds_idx)[::2] / COORD_SCALE
    max_lon = np.maximum.reduceat(pad_lon, bounds_idx)[::2] / COORD_SCALE

    # Multigraph keys: deterministic rank within each directed (u, v) group.
    seg_u, seg_v = refs[seg_a], refs[seg_b]
    dirs = core["dirs"][seg_way]
    n_seg = len(seg_a)
    fwd, bwd = dirs >= 0, dirs <= 0
    d_u = np.concatenate((seg_u[fwd], seg_v[bwd]))
    d_v = np.concatenate((seg_v[fwd], seg_u[bwd]))
    d_seg = np.concatenate((np.flatnonzero(fwd), np.flatnonzero(bwd)))
    d_back = np.concatenate((np.zeros(fwd.sum(), bool), np.ones(bwd.sum(), bool)))
    order = np.lexsort((d_back, d_seg, d_v, d_u))
    su, sv = d_u[order], d_v[order]
    new_group = np.ones(len(order), dtype=bool)
    new_group[1:] = (su[1:] != su[:-1]) | (sv[1:] != sv[:-1])
    group_start = np.maximum.accumulate(np.where(new_group, np.arange(len(order)), 0))
    keys = np.arange(len(order)) - group_start
    key_forward = np.full(n_seg, -1, dtype=np.int64)
    key_backward = np.full(n_seg, -1, dtype=np.int64)
    back_sorted = d_back[order]
    key_forward[d_seg[order][~back_sorted]] = keys[~back_sorted]
    key_backward[d_seg[order][back_sorted]] = keys[back_sorted]

    coords = np.column_stack((lat_i, lon_i)).astype("<i4")
    used_nodes = set(seg_u.tolist()) | set(seg_v.tolist())
    rings = coverage_rings or [[
        (float(lat_f.min()), float(lon_f.min())), (float(lat_f.min()), float(lon_f.max())),
        (float(lat_f.max()), float(lon_f.max())), (float(lat_f.max()), float(lon_f.min())),
    ]]
    lat_span = (float(lat_f.max()) - float(lat_f.min())) * 111.195
    lon_span = (float(lon_f.max()) - float(lon_f.min())) * 111.195 * np.cos(np.radians(float(lat_f.mean())))
    meta = {
        "schema_version": SCHEMA_VERSION,
        "region": region,
        "source": source,
        "source_file": pbf.name,
        "source_sha256": _sha256(pbf),
        "osm_timestamp": _osm_timestamp(pbf),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "coverage": [[list(p) for p in ring] for ring in rings],
        "area_km2": round(float(lat_span * lon_span), 1),
        "counts": {
            "ways": n_ways, "segments": int(n_seg), "directed_edges": int(fwd.sum() + bwd.sum()),
            "nodes": len(used_nodes), "barrier_nodes": len(set(tagged) & used_nodes),
            "restrictions": len(restrictions),
        },
        "unsupported_restrictions": unsupported,
        "dropped_ways": {**ways["dropped"], "missing nodes": incomplete},
    }

    out.parent.mkdir(parents=True, exist_ok=True)
    work_dir = work_dir or out.parent
    # A store is ~3.5x its PBF; leave headroom for the copy if crossing filesystems.
    require_free(work_dir, int(pbf.stat().st_size * STORE_SIZE_RATIO * 1.2), f"building {out.name}")
    temporary = work_dir / (out.name + ".building")
    temporary.unlink(missing_ok=True)
    try:
        conn = sqlite3.connect(temporary)
        conn.executescript("PRAGMA journal_mode=OFF; PRAGMA synchronous=OFF;" + SCHEMA)
        conn.executemany("INSERT INTO meta VALUES (?, ?)", ((k, json.dumps(v)) for k, v in meta.items()))
        conn.executemany("INSERT INTO tagsets VALUES (?, ?)", enumerate(ways["tagset_names"]))
        class_names = ways["class_names"]
        conn.executemany(
            "INSERT INTO segments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    i, int(core["way_ids"][w]), int(seg_u[i]), int(seg_v[i]),
                    None if key_forward[i] < 0 else int(key_forward[i]),
                    None if key_backward[i] < 0 else int(key_backward[i]),
                    float(seg_length[i]), int(core["ranks"][w]),
                    class_names[core["classes"][w]], int(core["tagsets"][w]),
                    coords[seg_a[i]:seg_b[i] + 1].tobytes(),
                )
                for i, w in enumerate(seg_way.tolist())
            ),
        )
        ranks = core["ranks"][seg_way]
        conn.executemany(
            "INSERT INTO segment_index VALUES (?, ?, ?, ?, ?, ?, ?)",
            zip(range(n_seg), min_lat.tolist(), max_lat.tolist(), min_lon.tolist(),
                max_lon.tolist(), ranks.tolist(), ranks.tolist()),
        )
        conn.executemany(
            "INSERT INTO tagged_nodes VALUES (?, ?)",
            ((n, json.dumps(t, sort_keys=True)) for n, t in sorted(tagged.items()) if n in used_nodes),
        )
        conn.executemany(
            "INSERT INTO restrictions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                (r.via_node, r.kind, r.from_way, r.to_way, r.turn,
                 json.dumps(sorted(r.except_modes)), r.mode)
                for r in restrictions if r.via_node in used_nodes
            ),
        )
        conn.commit()
        conn.close()
        move_into_place(temporary, out)
    finally:
        temporary.unlink(missing_ok=True)
    log.info("wrote %s (%.0fs)", out, time.monotonic() - started)
    return meta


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
                       source=f"OpenStreetMap ({config.source_url})", work_dir=layout.preprocessing)
    print(json.dumps({k: meta[k] for k in ("counts", "dropped_ways", "unsupported_restrictions", "osm_timestamp")}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
