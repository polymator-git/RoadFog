"""Benchmark static Dijkstra and A* on a built regional store, against OSRM.

    python -m benchmarks.static_search delhi-chandigarh [--verify] [--no-osrm]

Prints one JSON object per case. Graph loading, snapping and search are timed
separately; search memory is the tracemalloc peak of a second, traced run.
OSRM (public demo server) uses its own data snapshot and car speed profile.
"""

import argparse
import gc
import json
import resource
import sys
import time
import tracemalloc
from datetime import datetime, timezone

import httpx

from pathfinding.corridor import DEFAULT_EXPANSION
from pathfinding.evaluation import evaluate_route
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.forecast import ClearExposure
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate
from pathfinding.search.reference import reference_cost
from pathfinding.search.static import DistanceCost, FreeFlowTimeCost, static_route
from pathfinding.travel_time import FreeFlowTravelTime
from pathfinding.traversal import route_geometry, snap_tiers

CASES = {
    "delhi-chandigarh": ((28.6139, 77.2090), (30.7333, 76.7794)),
    "delhi-panipat": ((28.6139, 77.2090), (29.3909, 76.9635)),
    "delhi-gurugram": ((28.6315, 77.2167), (28.4950, 77.0890)),
    "ambala-chandigarh": ((30.3782, 76.7767), (30.7333, 76.7794)),
    "panipat-karnal": ((29.3909, 76.9635), (29.6857, 76.9905)),
    "delhi-local": ((28.7041, 77.1025), (28.7150, 77.1150)),
}
OSRM = "https://router.project-osrm.org/route/v1/driving"
DEPART = datetime(2026, 12, 20, 0, 30, tzinfo=timezone.utc)
SNAP_M = 250.0


def rss_gb() -> float:
    with open("/proc/self/statm") as f:
        return int(f.read().split()[1]) * resource.getpagesize() / 1e9


def osrm(origin: Coordinate, destination: Coordinate) -> dict | None:
    try:
        r = httpx.get(
            f"{OSRM}/{origin.lon},{origin.lat};{destination.lon},{destination.lat}",
            params={"overview": "full", "geometries": "geojson"},
            headers={"User-Agent": "fogroute-benchmark/0.1"}, timeout=30,
        )
        r.raise_for_status()
        route = r.json()["routes"][0]
    except (httpx.HTTPError, KeyError, IndexError) as error:
        return {"error": str(error)}
    return {
        "km": round(route["distance"] / 1000, 1),
        "minutes": round(route["duration"] / 60, 1),
        "points": [Coordinate(lat, lon) for lon, lat in route["geometry"]["coordinates"]],
    }


def coverage(graph, points, samples=200, tolerance_m=30.0) -> float:
    """Share of OSRM's route within ``tolerance_m`` of a loaded edge."""
    step = max(1, len(points) // samples)
    picked = points[::step]
    hits = sum(bool(graph.nearest_edges(p, tolerance_m)) for p in picked)
    return round(hits / len(picked), 3)


def run_case(name: str, verify: bool, use_osrm: bool) -> dict:
    origin, destination = (Coordinate(*p) for p in CASES[name])
    policy = FeasibilityPolicy()
    provider = RegionRegistry(load_regions()).select(origin, destination)
    out = {"case": name, "region": provider.region, "loads": []}

    for spec in DEFAULT_EXPANSION:
        gc.collect()
        t = time.perf_counter()
        graph = provider.corridor(origin, destination, spec)
        load_s = time.perf_counter() - t
        t = time.perf_counter()
        o_tiers = snap_tiers(graph, policy, origin, SNAP_M, None)
        d_tiers = snap_tiers(graph, policy, destination, SNAP_M, None)
        snap_s = time.perf_counter() - t
        out["loads"].append({
            "spec": spec.as_dict(), "load_s": round(load_s, 2), "snap_s": round(snap_s, 2),
            "nodes": len(graph.nodes), "edges": len(graph.edges), "rss_gb": round(rss_gb(), 2),
        })
        probe = static_route(graph, policy, origin, destination, DistanceCost(), algorithm="astar",
                             origin_tiers=o_tiers, destination_tiers=d_tiers)
        if probe.path.status == "ok":
            break
    else:
        out["status"] = probe.path.status
        return out

    costs = {"distance": DistanceCost(), "time": FreeFlowTimeCost(graph)}
    results = {}
    for objective, cost in costs.items():
        for algorithm in ("dijkstra", "astar"):
            kwargs = dict(algorithm=algorithm, origin_tiers=o_tiers, destination_tiers=d_tiers)
            gc.collect()
            route = static_route(graph, policy, origin, destination, cost, **kwargs)
            tracemalloc.start()
            static_route(graph, policy, origin, destination, cost, **kwargs)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            evaluation = evaluate_route(graph, route.path, DEPART, FreeFlowTravelTime(),
                                        ClearExposure(), policy=policy)
            line = route_geometry(graph, route.path)
            results[f"{objective}/{algorithm}"] = {
                "km": round(route.path.length_m / 1000, 2),
                "minutes": round(evaluation.metrics.drive_s / 60, 1),
                "cost": round(route.cost, 3),
                "search_s": round(route.stats.seconds, 3),
                "expanded": route.stats.expanded,
                "pushed": route.stats.pushed,
                "search_peak_mb": round(peak / 1e6, 1),
                "edges": len(route.path.edges),
                "geometry_points": len(line),
                "replay_valid": evaluation.valid,
                "farther_snap": any("farther road" in w for w in route.path.warnings),
            }
        a, d = results[f"{objective}/astar"], results[f"{objective}/dijkstra"]
        assert abs(a["cost"] - d["cost"]) <= 1e-6 * max(1.0, d["cost"]), (objective, a, d)
        if verify:
            # The oracle gets the same snap candidates the route ended up using.
            used = static_route(graph, policy, origin, destination, cost, **kwargs).path
            o_tier = next(t for t in o_tiers if used.origin in t)
            d_tier = next(t for t in d_tiers if used.destination in t)
            t = time.perf_counter()
            ref = reference_cost(graph, policy, o_tier, d_tier, cost)
            results[f"{objective}/networkx"] = {
                "cost": None if ref is None else round(ref, 3),
                "seconds": round(time.perf_counter() - t, 1),
                "snap_tiers": [o_tiers.index(o_tier), d_tiers.index(d_tier)],
            }
    out["results"] = results
    out["peak_rss_gb"] = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6, 2)

    if use_osrm:
        reference = osrm(origin, destination)
        if reference and "points" in reference:
            reference["corridor_coverage"] = coverage(graph, reference.pop("points"))
        out["osrm"] = reference
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="*", default=sorted(CASES))
    parser.add_argument("--verify", action="store_true", help="also run the NetworkX oracle")
    parser.add_argument("--no-osrm", action="store_true")
    args = parser.parse_args(argv)
    for name in args.cases:
        print(json.dumps(run_case(name, args.verify, not args.no_osrm)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
