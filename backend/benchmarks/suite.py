"""Fixed benchmark suite for the routing engine (synthetic exact + real regional).

    python -m benchmarks.suite synthetic [--held-out] > out.json
    python -m benchmarks.suite real [case ...] [--held-out] > out.json
    python -m benchmarks.suite compare base.json new.json

``synthetic``: seeded random grid graphs small enough for exhaustive oracles.
Measures, against the oracle: objective gap of the default (bucketed) search,
Pareto frontier recall and precision, departure-time optimisation gap versus
a brute-force grid of exact searches, exposure reduction of the
lowest-exposure route, and feasibility violations on replay.

``real``: journeys on the built Northern India store, each in its own
subprocess (clean peak RSS). Fog is the deterministic SYNTHETIC mock of
``benchmarks.time_dependent_search``: patches on the fastest route that clear
three minutes after it passes them. Measures cold and warm graph loading,
end-to-end latency through the API core (``api.optimize``), per-search
latency, labels, the objective and exposure of each role, violations, and
for ``--window`` a departure optimisation over a two-hour window.

``--held-out`` selects cases and seeds not used while tuning; report them
separately to catch overfitting.
"""

import argparse
import json
import math
import os
import random
import resource
import statistics
import subprocess
import sys
import time
from datetime import timedelta

os.environ.setdefault("FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE", "1")  # these benchmarks use made-up fog

TUNING_CASES = ["delhi-local", "delhi-gurugram", "panipat-karnal", "delhi-chandigarh"]
HELD_OUT_CASES = ["ambala-chandigarh", "delhi-panipat", "sonipat-rohtak", "chandigarh-ludhiana"]
EXTRA_CASES = {
    "sonipat-rohtak": ((28.9931, 77.0151), (28.8955, 76.6066)),
    "chandigarh-ludhiana": ((30.7333, 76.7794), (30.9010, 75.8573)),
}
TUNING_SEEDS = range(0, 30)
HELD_OUT_SEEDS = range(1000, 1020)


def peak_rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


# --- synthetic ---

def synthetic(seeds) -> dict:
    sys.path.insert(0, "tests")
    from pathfinding.alternatives import Preferences, generate_alternatives
    from pathfinding.costs import DetourBounds, ObjectiveWeights, ReferenceScales, objective
    from pathfinding.departure import DepartureOptions, DepartureWindow, optimise_departure
    from pathfinding.evaluation import evaluate_route
    from pathfinding.feasibility import FeasibilityPolicy
    from pathfinding.search.context import SearchContext
    from pathfinding.search.multiobjective import pareto_routes
    from pathfinding.search.reference import exhaustive_pareto, exhaustive_time_dependent
    from pathfinding.search.time_dependent import search_route
    from test_static_search import random_graph
    from test_time_dependent import DEPART, FREE, random_fog, random_point_on_grid

    car = FeasibilityPolicy()
    weights = ObjectiveWeights(time=1.0, exposure=1.0)
    rows = []
    for seed in seeds:
        rng = random.Random(7000 + seed)
        graph = random_graph(seed, size=4 + seed % 2)
        o, d = random_point_on_grid(rng), random_point_on_grid(rng)
        fog = random_fog(rng, 1500)
        ctx = SearchContext(graph, car, FREE, fog, DEPART, o, d, max_snap_m=600)
        if not ctx.origin_tiers or not ctx.destination_tiers:
            continue
        fastest = search_route(ctx, ObjectiveWeights(time=1.0), ReferenceScales(1, 1, 1), time_resolution_s=0)
        if fastest.path.status != "ok":
            continue
        base = evaluate_route(graph, fastest.path, DEPART, FREE, fog).metrics
        if base.drive_s < 30:
            continue  # ends snap (almost) together: nothing to compare
        scales = ReferenceScales.from_baseline(base, base.exposure or 1.0)
        horizon = base.drive_s * 1.5
        row = {"seed": seed}
        t = time.perf_counter()
        default = search_route(ctx, weights, scales, max_duration_s=horizon)
        row["search_s"] = time.perf_counter() - t
        row["expanded"] = default.stats.expanded
        oracle = exhaustive_time_dependent(graph, car, ctx.origin_tiers[0], ctx.destination_tiers[0], DEPART, FREE,
                                           fog, weights, scales, max_duration_s=horizon)
        if oracle is not None and default.path.status == "ok" and default.path.origin in ctx.origin_tiers[0] \
                and default.path.destination in ctx.destination_tiers[0]:
            row["objective_gap"] = default.cost / oracle[0] - 1 if oracle[0] > 0 else 0.0
        # Pareto (exact mode) versus exhaustive frontier.
        front = pareto_routes(ctx, max_duration_s=horizon, time_resolution_s=0, timeout_s=30)
        truth = exhaustive_pareto(graph, car, ctx.origin_tiers[0], ctx.destination_tiers[0], DEPART, FREE, fog,
                                  max_duration_s=horizon)
        if front.status == "ok" and truth and all(r.path.origin in ctx.origin_tiers[0] for r in front.routes):
            found, exp = [r.vector for r in front.routes], [tuple(x) for x in truth]

            def match(a, b):
                return all(abs(x - y) <= 1e-6 * max(1, abs(y)) for x, y in zip(a, b))
            row["pareto_recall"] = sum(any(match(f, e) for f in found) for e in exp) / len(exp)
            row["pareto_precision"] = sum(any(match(f, e) for e in exp) for f in found) / len(found)
        # Alternatives: exposure reduction and violations.
        alts = generate_alternatives(ctx, Preferences(detour=DetourBounds(max_extra_ratio=0.5)))
        if alts.status == "ok":
            low = next(c for c in alts.candidates if "lowest_exposure" in c.roles)
            first = alts.candidates[0]
            if first.metrics.exposure:
                row["exposure_reduction"] = 1 - (low.metrics.exposure or 0) / first.metrics.exposure
            row["violations"] = sum(len(c.evaluation.problems) for c in alts.candidates)
        # Departure: optimiser versus brute force over a 5-minute grid of exact searches.
        window = DepartureWindow(DEPART, DEPART + timedelta(minutes=30))
        opts = DepartureOptions(weights=weights, wait_weight=0.5, coarse_step_s=600, refine_step_s=150,
                                time_resolution_s=0, max_searches=50)
        t = time.perf_counter()
        dep = optimise_departure(ctx, window, opts)
        row["departure_s"] = time.perf_counter() - t
        if dep.status == "ok":
            row["departure_searches"] = dep.stats.searches
            brute, brute_searches = math.inf, 0
            for k in range(0, 13):
                wait = k * 150.0
                c = ctx.for_departure(DEPART + timedelta(seconds=wait))
                r = search_route(c, weights, dep.scales, time_resolution_s=0, max_duration_s=dep.drive_limit_s)
                brute_searches += 1
                if r.path.status == "ok":
                    ev = evaluate_route(graph, r.path, c.start, FREE, fog)
                    m = ev.metrics.__class__(ev.metrics.drive_s, ev.metrics.length_m, ev.metrics.exposure,
                                             ev.metrics.exposure_status, wait)
                    s = objective(m, weights, dep.scales, wait_weight=0.5)
                    if s.rankable:
                        brute = min(brute, s.value)
            row["departure_gap"] = dep.best.value / brute - 1 if math.isfinite(brute) else None
            row["brute_searches"] = brute_searches
        rows.append(row)

    def agg(key, fn=statistics.mean, rows=rows):
        vals = [r[key] for r in rows if r.get(key) is not None]
        return round(fn(vals), 6) if vals else None

    # Medium graphs: too big for enumeration; the exact search (validated
    # against the oracle above and in the tests) is the reference.
    from benchmarks.time_dependent_search import synthetic_fog
    from pathfinding.search.static import FreeFlowTimeCost, static_route
    medium = []
    for seed in seeds:
        rng = random.Random(9000 + seed)
        size = 10 + seed % 5
        graph = random_graph(5000 + seed, size=size)
        span = 0.005 * (size - 1)
        o = random_point_on_grid(rng).__class__(28 + rng.uniform(0, 0.2) * span, 77 + rng.uniform(0, 0.2) * span)
        d = o.__class__(28 + rng.uniform(0.8, 1) * span, 77 + rng.uniform(0.8, 1) * span)
        ctx0 = SearchContext(graph, car, FREE, None, DEPART, o, d, max_snap_m=600)
        if not ctx0.origin_tiers or not ctx0.destination_tiers:
            continue
        fastest = static_route(graph, car, o, d, FreeFlowTimeCost(graph), origin_tiers=ctx0.origin_tiers,
                               destination_tiers=ctx0.destination_tiers)
        if fastest.path.status != "ok":
            continue
        from pathfinding.forecast import SyntheticFogExposure
        clear = evaluate_route(graph, fastest.path, DEPART, FREE, SyntheticFogExposure())
        if clear.metrics.drive_s < 120:
            continue
        fog = synthetic_fog(graph, fastest, clear)
        ctx = SearchContext(graph, car, FREE, fog, DEPART, o, d, max_snap_m=600)
        base = evaluate_route(graph, fastest.path, DEPART, FREE, fog).metrics
        scales = ReferenceScales.from_baseline(base, base.exposure or 1.0)
        horizon = base.drive_s * 1.25
        row = {"seed": seed, "edges": len(graph.edges)}
        t = time.perf_counter()
        default = search_route(ctx, weights, scales, max_duration_s=horizon)
        row["search_s"], row["expanded"] = time.perf_counter() - t, default.stats.expanded
        exact = search_route(ctx.for_departure(DEPART), weights, scales, max_duration_s=horizon, time_resolution_s=0)
        if default.path.status == "ok" and exact.path.status == "ok" and exact.stats.exact:
            row["objective_gap"] = default.cost / exact.cost - 1
        t = time.perf_counter()
        alts = generate_alternatives(ctx.for_departure(DEPART), Preferences())
        row["alternatives_s"] = time.perf_counter() - t
        if alts.status == "ok":
            low = next(c for c in alts.candidates if "lowest_exposure" in c.roles)
            if alts.candidates[0].metrics.exposure:
                row["exposure_reduction"] = 1 - (low.metrics.exposure or 0) / alts.candidates[0].metrics.exposure
            row["violations"] = sum(len(c.evaluation.problems) for c in alts.candidates)
            row["candidates"] = len(alts.candidates)
        medium.append(row)

    return {
        "medium_instances": len(medium),
        "medium_objective_gap_mean": agg("objective_gap", rows=medium),
        "medium_objective_gap_max": agg("objective_gap", max, rows=medium),
        "medium_exposure_reduction_mean": agg("exposure_reduction", rows=medium),
        "medium_violations": sum(r.get("violations", 0) for r in medium),
        "medium_candidates_mean": agg("candidates", rows=medium),
        "medium_search_ms_mean": round(1000 * (agg("search_s", rows=medium) or 0), 3),
        "medium_alternatives_ms_mean": round(1000 * (agg("alternatives_s", rows=medium) or 0), 3),
        "medium_expanded_mean": agg("expanded", rows=medium),
        "instances": len(rows),
        "objective_gap_mean": agg("objective_gap"), "objective_gap_max": agg("objective_gap", max),
        "pareto_recall_mean": agg("pareto_recall"), "pareto_precision_mean": agg("pareto_precision"),
        "exposure_reduction_mean": agg("exposure_reduction"),
        "violations": sum(r.get("violations", 0) for r in rows),
        "departure_gap_mean": agg("departure_gap"), "departure_gap_max": agg("departure_gap", max),
        "departure_searches_mean": agg("departure_searches"), "brute_searches": agg("brute_searches"),
        "search_ms_mean": round(1000 * agg("search_s"), 3), "departure_ms_mean": round(1000 * agg("departure_s"), 3),
        "expanded_mean": agg("expanded"),
        "rows": rows,
    }


# --- real ---

def real_case(name: str, window: bool) -> dict:
    from benchmarks.static_search import CASES, DEPART, SNAP_M
    from benchmarks.time_dependent_search import synthetic_fog
    from pathfinding import api
    from pathfinding.evaluation import evaluate_route
    from pathfinding.feasibility import FeasibilityPolicy
    from pathfinding.forecast import SyntheticFogExposure
    from pathfinding.schemas import Coordinate
    from pathfinding.search.static import FreeFlowTimeCost, static_route
    from pathfinding.travel_time import FreeFlowTravelTime
    from pathfinding.traversal import snap_tiers

    cases = {**CASES, **EXTRA_CASES}
    origin, destination = (Coordinate(*p) for p in cases[name])
    engine = api.default_engine()
    out = {"case": name}

    # Cold load, then the fog mock built from the fastest route (as the other benchmarks do).
    t = time.perf_counter()
    provider = engine.select_provider(origin, destination)
    graph, info, ok = engine._graph(provider, origin, destination, FeasibilityPolicy(), DEPART, SNAP_M,
                                    lambda g: (True, None))
    out["load_cold_s"] = round(time.perf_counter() - t, 3)
    out["edges"] = len(graph.edges)
    out["rss_after_load_mb"] = round(peak_rss_mb())
    t = time.perf_counter()
    engine._graph(provider, origin, destination, FeasibilityPolicy(), DEPART, SNAP_M, lambda g: (True, None))
    out["load_warm_s"] = round(time.perf_counter() - t, 4)
    policy = FeasibilityPolicy()
    o, d = snap_tiers(graph, policy, origin, SNAP_M, DEPART), snap_tiers(graph, policy, destination, SNAP_M, DEPART)
    fastest = static_route(graph, policy, origin, destination, FreeFlowTimeCost(graph), origin_tiers=o,
                           destination_tiers=d)
    clear = evaluate_route(graph, fastest.path, DEPART, FreeFlowTravelTime(), SyntheticFogExposure())
    fog = synthetic_fog(graph, fastest, clear)
    patches = [{"lat": z.center.lat, "lon": z.center.lon, "radius_m": z.radius_m, "intensity": z.intensity,
                "end": z.end.isoformat()} for z in fog.zones]
    body = {"origin": {"lat": origin.lat, "lon": origin.lon},
            "destination": {"lat": destination.lat, "lon": destination.lon},
            "departure_time": DEPART.isoformat(), "exposure": {"patches": patches},
            "options": {"time_budget_s": 60, "include_geometry": True}}
    if window:
        body["latest_departure"] = (DEPART + timedelta(hours=2)).isoformat()
        body["preferences"] = {"wait_weight": 0.5}
    request = api.OptimizeRouteRequest.model_validate(body)
    t = time.perf_counter()
    response = api.optimize(request, engine)
    out["end_to_end_s"] = round(time.perf_counter() - t, 3)
    json.dumps(response)  # serialisable
    out["status"] = response["status"]
    out["timings"] = response["timings"]
    out["routes"] = [{"roles": "+".join(r["roles"]), "drive_min": round(r["drive_s"] / 60, 2),
                      "km": round(r["length_m"] / 1000, 2), "exposure": r["exposure"]["value"],
                      "J": r["objective"]["value"], "approximate": r["approximate"], "valid": r["valid"]}
                     for r in response["routes"]]
    out["violations"] = sum(not r["valid"] for r in response["routes"])
    out["rejected"] = [r["reason"] for r in response["rejected"]]
    out["warnings"] = [w for w in response["warnings"] if "truncated" in w or "budget" in w]
    if response["departure_optimisation"]:
        dep = response["departure_optimisation"]
        out["departure"] = {"best_wait_min": round(dep["best"]["wait_s"] / 60, 1), "best_J": dep["best"]["objective"],
                            "leave_now_J": dep["leave_now"]["objective"] if dep["leave_now"] else None,
                            "stats": dep["stats"]}
    out["peak_rss_mb"] = round(peak_rss_mb())
    return out


def run_real(cases, window) -> list:
    results = []
    for name in cases:
        cmd = [sys.executable, "-m", "benchmarks.suite", "_real_one", name] + (["--window"] if window else [])
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            results.append({"case": name, "error": proc.stderr[-2000:]})
            continue
        results.append(json.loads(proc.stdout.strip().splitlines()[-1]))
    return results


# --- compare ---

def compare(a_path, b_path) -> None:
    a, b = json.load(open(a_path)), json.load(open(b_path))
    if "real" in a:
        by = {r["case"]: r for r in a["real"]}
        for r in b["real"]:
            p = by.get(r["case"])
            if not p or "error" in p or "error" in r:
                print(r["case"], "missing/error")
                continue
            ra = {x["roles"]: x for x in p["routes"]}
            print(f"{r['case']:22s} e2e {p['end_to_end_s']:7.2f} -> {r['end_to_end_s']:7.2f} s"
                  f"  load {p['load_cold_s']:5.2f} -> {r['load_cold_s']:5.2f}"
                  f"  rss {p['peak_rss_mb']} -> {r['peak_rss_mb']} MB")
            for x in r["routes"]:
                y = ra.get(x["roles"])
                was = f"J {y['J']} exp {y['exposure']}" if y else "new"
                print(f"   {x['roles']:40s} J {x['J']} exp {x['exposure']}  (was {was})")
    for key in ("synthetic",):
        if key in a and key in b:
            for k, v in b[key].items():
                if k != "rows":
                    print(f"  {k:28s} {a[key].get(k)} -> {v}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("mode", choices=["synthetic", "real", "compare", "_real_one"])
    parser.add_argument("args", nargs="*")
    parser.add_argument("--held-out", action="store_true")
    parser.add_argument("--window", action="store_true")
    ns = parser.parse_args(argv)
    if ns.mode == "compare":
        compare(*ns.args)
    elif ns.mode == "_real_one":
        print(json.dumps(real_case(ns.args[0], ns.window)))
    elif ns.mode == "synthetic":
        print(json.dumps({"synthetic": synthetic(HELD_OUT_SEEDS if ns.held_out else TUNING_SEEDS)}))
    else:
        cases = ns.args or (HELD_OUT_CASES if ns.held_out else TUNING_CASES)
        print(json.dumps({"real": run_real(cases, ns.window)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
