"""Compare corridor-graph loading from regional stores on different disks.

    python -m benchmarks.storage_load LABEL=PATH [LABEL=PATH ...] [--warm-runs N]

For a cold measurement, drop the page cache first (needs root):

    sudo sh -c 'sync; echo 3 > /proc/sys/vm/drop_caches'

The first pass over the cases is then cold for every store, since stores on
different disks share no cached pages. Cases run in a fixed order, so later
cases in the cold pass may reuse pages read by earlier ones; the order is the
same for every store. Graph loading is ``RegionalGraphProvider.corridor``:
SQLite reads plus building the in-memory graph.
"""

import argparse
import json
import statistics
import sys
import time
from pathlib import Path

from pathfinding.corridor import CorridorSpec
from pathfinding.schemas import Coordinate
from pathfinding.store import RegionalGraphProvider

# Demonstration journeys only; short first so the long one is not pre-warmed by them.
CASES = {
    "delhi-local": ((28.7041, 77.1025), (28.7150, 77.1150)),
    "panipat-karnal": ((29.3909, 76.9635), (29.6857, 76.9905)),
    "delhi-chandigarh": ((28.6139, 77.2090), (30.7333, 76.7794)),
}


def timed(fn):
    started = time.perf_counter()
    value = fn()
    return value, time.perf_counter() - started


def bench(label: str, path: Path, warm_runs: int) -> dict:
    provider, open_s = timed(lambda: RegionalGraphProvider(path))
    out = {"store": label, "open_s": round(open_s, 3), "cases": {}}
    for name, (a, b) in CASES.items():
        origin, destination = Coordinate(*a), Coordinate(*b)
        graph, cold = timed(lambda: provider.corridor(origin, destination, CorridorSpec()))
        out["cases"][name] = {"edges": len(graph.edges), "cold_s": round(cold, 2)}
    for name, (a, b) in CASES.items():
        origin, destination = Coordinate(*a), Coordinate(*b)
        warm = [timed(lambda: provider.corridor(origin, destination, CorridorSpec()))[1]
                for _ in range(warm_runs)]
        out["cases"][name]["warm_s"] = round(statistics.median(warm), 2)
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("stores", nargs="+", metavar="LABEL=PATH")
    parser.add_argument("--warm-runs", type=int, default=3)
    args = parser.parse_args(argv)
    for spec in args.stores:
        label, _, path = spec.partition("=")
        print(json.dumps(bench(label, Path(path), args.warm_runs)), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
