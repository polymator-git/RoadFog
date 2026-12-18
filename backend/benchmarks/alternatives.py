"""Benchmark route alternatives on a built regional store, with SYNTHETIC fog.

    python -m benchmarks.alternatives [case ...] [--pareto-cases ...] [--pareto-timeout S]

Fog is the deterministic mock from ``benchmarks.time_dependent_search``:
patches on the fastest route that clear three minutes after it passes them.
It is not a forecast. For each case this reports graph loading, the shared
lower-bound computation, each search, total latency, the tracemalloc peak of
a second (traced) run on a fresh context, and every candidate's replayed
metrics. Optionally runs the bucketed Pareto search with a time limit, at
the noise tolerance and at a coarse epsilon (approximate).
"""

import argparse
import gc
import json
import sys
import time
import tracemalloc

from benchmarks.static_search import CASES, DEPART, SNAP_M
from benchmarks.time_dependent_search import synthetic_fog
from pathfinding.alternatives import Preferences, generate_alternatives, overlap
from pathfinding.corridor import DEFAULT_EXPANSION
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import SyntheticFogExposure
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate
from pathfinding.search.context import SearchContext
from pathfinding.search.multiobjective import pareto_routes
from pathfinding.search.static import FreeFlowTimeCost, static_route
from pathfinding.travel_time import FreeFlowTravelTime
from pathfinding.traversal import snap_tiers


def load(name):
    origin, destination = (Coordinate(*p) for p in CASES[name])
    policy, travel = FeasibilityPolicy(), FreeFlowTravelTime()
    provider = RegionRegistry(load_regions()).select(origin, destination)
    for spec in DEFAULT_EXPANSION:
        started = time.perf_counter()
        graph = provider.corridor(origin, destination, spec)
        load_s = time.perf_counter() - started
        o = snap_tiers(graph, policy, origin, SNAP_M, DEPART)
        d = snap_tiers(graph, policy, destination, SNAP_M, DEPART)
        fastest = static_route(graph, policy, origin, destination, FreeFlowTimeCost(graph),
                               origin_tiers=o, destination_tiers=d)
        if fastest.path.status == "ok":
            clear = evaluate_route(graph, fastest.path, DEPART, travel, SyntheticFogExposure())
            return origin, destination, policy, travel, graph, o, d, synthetic_fog(graph, fastest, clear), load_s
    raise RuntimeError(f"{name}: no route in any corridor")


def run_case(name, prefs, pareto, pareto_timeout, tolerances):
    origin, destination, policy, travel, graph, o, d, fog, load_s = load(name)

    def context():
        return SearchContext(graph, policy, travel, fog, DEPART, origin, destination,
                             origin_tiers=o, destination_tiers=d)

    gc.collect()
    ctx = context()
    result = generate_alternatives(ctx, prefs)
    out = {"case": name, "edges": len(graph.edges), "load_s": round(load_s, 2), "status": result.status,
           "timings": result.timings, "bound_searches": ctx.stats.bound_searches,
           "exposure_calls": ctx.stats.exposure_calls, "exposure_cache_hits": ctx.stats.exposure_hits,
           "horizon_min": round(result.horizon_s / 60, 1) if result.horizon_s else None}
    base = result.candidates[0] if result.candidates else None
    out["candidates"] = [{
        "roles": "+".join(c.roles), "minutes": round(c.metrics.drive_s / 60, 1),
        "km": round(c.metrics.length_m / 1000, 1),
        "exposure": None if c.metrics.exposure is None else round(c.metrics.exposure, 1),
        "overlap_with_fastest": round(overlap(c.evaluation, base.evaluation), 2),
        "approximate": c.approximate, "search_s": round(c.search_s, 2), "valid": c.evaluation.valid,
        "explanation": c.explanation,
    } for c in result.candidates]
    out["rejected"] = [{"role": r.role, "reason": r.reason} for r in result.rejected]

    gc.collect()
    tracemalloc.start()
    generate_alternatives(context(), prefs)
    out["traced_peak_mb"] = round(tracemalloc.get_traced_memory()[1] / 1e6, 1)
    tracemalloc.stop()

    for tolerance in tolerances if pareto else ():
        gc.collect()
        ctx = context()
        tracemalloc.start()
        front = pareto_routes(ctx, max_duration_s=result.horizon_s, time_resolution_s=prefs.time_resolution_s,
                              timeout_s=pareto_timeout, tolerance=tolerance)
        peak = tracemalloc.get_traced_memory()[1] / 1e6
        tracemalloc.stop()
        s = front.stats
        out.setdefault("pareto", []).append({
            "tolerance": tolerance, "traced_peak_mb": round(peak, 1),
            "status": front.status, "routes": len(front.routes), "seconds": round(s.seconds, 2),
            "labels": s.labels, "expanded": s.expanded, "max_labels_at_state": s.max_labels_at_state,
            "approximate_merges": s.approximate_merges, "truncated": s.truncated,
            "front": [[round(r.drive_s / 60, 1), round(r.length_m / 1000, 1), round(r.exposure, 1)]
                      for r in front.routes],
        })
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("cases", nargs="*", default=["delhi-local", "delhi-gurugram", "panipat-karnal",
                                                      "delhi-panipat", "delhi-chandigarh"])
    parser.add_argument("--pareto-cases", nargs="*", default=["delhi-local", "panipat-karnal", "delhi-gurugram"])
    parser.add_argument("--pareto-timeout", type=float, default=120.0)
    parser.add_argument("--pareto-tolerance", nargs=3, type=float, action="append", metavar=("S", "M", "R"),
                        help="epsilon (seconds, metres, exposure); repeat for several runs")
    args = parser.parse_args(argv)
    tolerances = [tuple(t) for t in args.pareto_tolerance or [(1e-6, 1e-6, 1e-6), (30.0, 200.0, 10.0)]]
    prefs = Preferences()
    for name in args.cases:
        print(json.dumps(run_case(name, prefs, name in args.pareto_cases, args.pareto_timeout, tolerances)),
              flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
