"""Benchmark time-dependent search on a built regional store, with SYNTHETIC fog.

    python -m benchmarks.time_dependent_search [case ...] [--resolutions 0 10 60 300 inf]

The fog is a deterministic mock, not a forecast: circular patches centred at
35% and 65% along the fastest route, each lasting from departure until three
minutes after the fastest route would reach it. The fastest route therefore
drives through fog, and later arrivals or other roads may avoid it.

For each time resolution (0 = exact, inf = node-only) it reports the
objective, its gap to the reference (the exact result, or else the finest
resolution that finished, named in ``reference``), drive time, exposure, labels,
expansions, search seconds (excluding graph loading and snapping) and the
tracemalloc peak of a second, traced run. Every route is replayed through
``evaluate_route``; ``replay_ok`` means same arrival, same J and no violation.
"""

import argparse
import gc
import json
import math
import sys
import time
import tracemalloc
from datetime import timedelta

from benchmarks.static_search import CASES, DEPART, SNAP_M
from pathfinding.corridor import DEFAULT_EXPANSION
from pathfinding.costs import ObjectiveWeights, ReferenceScales, objective
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import FogZone, SyntheticFogExposure
from pathfinding.geo import edge_profile, point_at
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate
from pathfinding.search.static import FreeFlowTimeCost, static_route
from pathfinding.search.time_dependent import time_dependent_route
from pathfinding.travel_time import FreeFlowTravelTime
from pathfinding.traversal import route_geometry, snap_tiers

WEIGHTS = ObjectiveWeights(time=1.0, exposure=1.0)
EXPOSURE_REF = 600.0   # synthetic fog-seconds; mock scale
DETOUR_RATIO = 0.25    # horizon: 25% over the fastest free-flow route
TRACE_LIMIT_S = 60.0
FOG_AFTER_MIN = 3      # each patch clears this long after the fastest route reaches it   # skip the traced (memory) rerun for slower searches


def synthetic_fog(graph, fastest, evaluation) -> SyntheticFogExposure:
    line = route_geometry(graph, fastest.path)
    profile = edge_profile(tuple(line))
    length = profile[-1]
    driven = 0.0
    passed = []  # (metres driven, time) at the end of each traversal
    for t in evaluation.traversals:
        driven += t.length_m
        passed.append((driven, t.exit_time))
    zones = []
    for share in (0.35, 0.65):
        centre = point_at(tuple(line), profile, share)
        # When the fastest route passes the centre, from its replayed timestamps.
        reached = next(when for metres, when in passed if metres >= share * length)
        zones.append(FogZone(centre, max(1_500.0, 0.04 * length), 1.0, None, reached + timedelta(minutes=FOG_AFTER_MIN)))
    return SyntheticFogExposure(zones, spacing_m=200.0)


def run_case(name: str, resolutions, timeout_s: float) -> dict:
    origin, destination = (Coordinate(*p) for p in CASES[name])
    policy = FeasibilityPolicy()
    travel = FreeFlowTravelTime()
    provider = RegionRegistry(load_regions()).select(origin, destination)
    out = {"case": name, "region": provider.region}
    for spec in DEFAULT_EXPANSION:
        t = time.perf_counter()
        graph = provider.corridor(origin, destination, spec)
        out["load_s"] = round(time.perf_counter() - t, 2)
        o_tiers = snap_tiers(graph, policy, origin, SNAP_M, DEPART)
        d_tiers = snap_tiers(graph, policy, destination, SNAP_M, DEPART)
        fastest = static_route(graph, policy, origin, destination, FreeFlowTimeCost(graph),
                               origin_tiers=o_tiers, destination_tiers=d_tiers)
        if fastest.path.status == "ok":
            break
    else:
        return {**out, "status": fastest.path.status}
    out["edges"] = len(graph.edges)

    clear = evaluate_route(graph, fastest.path, DEPART, travel, SyntheticFogExposure())
    fog = synthetic_fog(graph, fastest, clear)
    base = evaluate_route(graph, fastest.path, DEPART, travel, fog, policy=policy)
    scales = ReferenceScales.from_baseline(base.metrics, EXPOSURE_REF)
    horizon = base.metrics.drive_s * (1 + DETOUR_RATIO)
    out["fog"] = [{"radius_km": round(z.radius_m / 1000, 1),
                   "ends_min": round((z.end - DEPART).total_seconds() / 60)} for z in fog.zones]
    out["fastest"] = {
        "J": round(objective(base.metrics, WEIGHTS, scales).value, 4),
        "minutes": round(base.metrics.drive_s / 60, 1), "km": round(base.metrics.length_m / 1000, 1),
        "exposure": round(base.metrics.exposure, 1),
        "static_search_s": round(fastest.stats.seconds, 2),
    }

    kwargs = dict(max_duration_s=horizon, origin_tiers=o_tiers, destination_tiers=d_tiers,
                  timeout_s=timeout_s, max_labels_per_state=10_000)
    rows, ref_j = {}, None
    for resolution in resolutions:
        gc.collect()
        result = time_dependent_route(graph, policy, origin, destination, DEPART, travel, fog,
                                      WEIGHTS, scales, time_resolution_s=resolution, **kwargs)
        s = result.stats
        row = {"status": result.path.status, "search_s": round(s.seconds, 2), "labels": s.labels,
               "expanded": s.expanded, "max_labels_at_state": s.max_labels_at_state,
               "approx_merges": s.approximate_merges, "pruned_loops": s.pruned_loops,
               "pruned_horizon": s.pruned_horizon, "truncated": s.truncated, "exact": s.exact}
        if result.path.status == "ok":
            replay = evaluate_route(graph, result.path, DEPART, travel, fog, policy=policy)
            score = objective(replay.metrics, WEIGHTS, scales)
            row.update({
                "J": round(result.cost, 4),
                "minutes": round(replay.metrics.drive_s / 60, 1),
                "km": round(replay.metrics.length_m / 1000, 1),
                "exposure": round(replay.metrics.exposure, 1),
                "replay_ok": (replay.valid and replay.arrival == result.arrival
                              and math.isclose(score.value, result.cost, rel_tol=1e-9)),
            })
            if ref_j is None and not s.truncated:
                ref_j = result.cost
                out["reference"] = "exact" if resolution == 0 else f"{resolution:g}s"
            if ref_j is not None:
                row["gap_pct"] = round(100 * (result.cost - ref_j) / ref_j, 2)
        if s.seconds <= TRACE_LIMIT_S:
            gc.collect()
            tracemalloc.start()
            time_dependent_route(graph, policy, origin, destination, DEPART, travel, fog,
                                 WEIGHTS, scales, time_resolution_s=resolution, **kwargs)
            row["search_peak_mb"] = round(tracemalloc.get_traced_memory()[1] / 1e6, 1)
            tracemalloc.stop()
        rows["exact" if resolution == 0 else "node-only" if math.isinf(resolution) else f"{resolution:g}s"] = row
    out["runs"] = rows
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*", default=["delhi-local", "delhi-gurugram", "panipat-karnal",
                                                      "delhi-panipat", "delhi-chandigarh"])
    parser.add_argument("--resolutions", nargs="+", type=float, default=[0, 10, 60, 300, math.inf])
    parser.add_argument("--timeout", type=float, default=600.0)
    args = parser.parse_args(argv)
    for name in args.cases:
        print(json.dumps(run_case(name, args.resolutions, args.timeout)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
