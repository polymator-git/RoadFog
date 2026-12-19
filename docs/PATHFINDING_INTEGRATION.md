# Pathfinding integration

## Python interface

```python
import asyncio
from services.graph_fog_scoring import score_road_graph, edge_cost

graph = {
    "nodes": [
        {"node_id": "node_1", "lat": 28.6139, "lon": 77.2090},
        {"node_id": "node_2", "lat": 28.6250, "lon": 77.2200},
    ],
    "edges": [
        {"edge_id": "edge_1", "source": "node_1", "target": "node_2",
         "length_m": 1650, "travel_time_s": 150},
    ],
}

result = asyncio.run(score_road_graph(
    graph,
    "2026-12-19T12:00:00Z",
    vehicle_profile={"speed_kmh": 60},
    scoring_config={"max_sample_spacing_m": 500},
))

for edge in result["edges"]:
    # Or use edge["balanced_cost"] / edge["fog_averse_cost"] directly.
    cost = edge_cost(edge, mode="fog_averse")
```

The teammate supplies only the graph, departure time and optional travel-time
or speed information. Node and edge IDs are returned unchanged. Directed edges
are preserved as separate records; no connectivity is inferred or modified.

## Input contract

```json
{
  "nodes": [{"node_id": "node_1", "lat": 28.6139, "lon": 77.2090}],
  "edges": [{"edge_id": "edge_1", "source": "node_1", "target": "node_2",
             "length_m": 1650, "travel_time_s": 150}]
}
```

`length_m` is optional and is calculated geodesically when absent. Prefer
`travel_time_s` from the routing engine. Otherwise an edge `speed_kmh`, a
vehicle-profile `speed_kmh`, or the configured default is used.

## Output contract

Each node includes `node_id`, coordinates, `arrival_time`, the three scores,
category, confidence, data quality, contributing features and source.

Each edge includes `edge_id`, `source`, `target`, `length_m`, `sample_count`,
distance-weighted mean and maximum fog/visibility/combined risk, minimum
predicted visibility, high-risk distance fraction, category, confidence,
entry/exit time, traversal time, and non-negative `distance_cost`,
`balanced_cost` and `fog_averse_cost` values.

If required weather features are unavailable, a point is returned with
`status: UNAVAILABLE` rather than receiving a fabricated value. An edge can
therefore be `PARTIAL` or `UNAVAILABLE` without crashing the whole graph.

## HTTP endpoints

### `POST /api/score-road-graph`

```json
{
  "graph": {"nodes": [], "edges": []},
  "departure_time": "2026-12-19T12:00:00Z",
  "vehicle_profile": {"speed_kmh": 60},
  "scoring_config": {"max_sample_spacing_m": 1000,
                      "fog_penalty_lambda": 2.0}
}
```

### `POST /api/score-route`

```json
{
  "route": {
    "coordinates": [[77.2090, 28.6139], [77.2200, 28.6250]],
    "travel_time_s": [150]
  },
  "departure_time": "2026-12-19T12:00:00Z"
}
```

## Cost modes

The base formula is:

`cost = length_m * (1 + lambda * combined_edge_risk_score / 100)`

`distance` uses lambda 0, `balanced` uses lambda 1 and `fog_averse` uses
lambda 3 by default. A caller can provide its own non-negative lambda or use
the raw risk attributes in a different time/distance objective.

## Integrated routing branch

The teammate's typed directed-multigraph engine is under
`backend/pathfinding/`. It is mounted at `/api/v1/optimize-route` and keeps
graph loading, search, exposure evaluation and route reconstruction separate.
The only registered implementation is `time_dependent_astar`. The legacy
values `algorithm="astar"` and `algorithm="time_dependent"` are compatibility
aliases to that same implementation, not separate algorithms. Dijkstra is
rejected because it has not been implemented.

Use `exposure.model="open_meteo"` to select the real Open-Meteo adapter. The
default remains synthetic for development compatibility and is clearly marked
in responses. The Open-Meteo adapter returns heuristic 0–100 risk as
provisional risk-seconds, never as a calibrated fog probability. Forecast
visibility also reduces effective speed through configurable monotonic factors,
so arrival times are recomputed by the time-dependent search. Missing forecast
data makes exposure unavailable; it is not treated as safe.

## Regional road store

The configured region is `india-northern`, backed by the Geofabrik Northern
Zone PBF and polygon in `backend/pathfinding/regions.toml`. Build it with:

```bash
PYTHONPATH=backend python -m pathfinding.ingest india-northern
```

The command downloads the PBF and boundary into `FOGROUTE_DATA_DIR/datasets`
(default: `$XDG_DATA_HOME/fogroute/datasets`), uses `osmium` to extract
drivable OSM ways, and writes an indexed SQLite store to
`FOGROUTE_DATA_DIR/stores/india-northern.sqlite`. The store preserves nodes,
directed edges, OSM geometry, road classes, speed tags, restrictions and build
metadata. `RegionRegistry` selects a built store covering both endpoints;
`RegionalGraphProvider.corridor` loads a straight-line corridor, and snapping
uses a configurable 250 m default. The current local build was validated on
the 2026-12-17 Geofabrik extract: 3,180,265 nodes, 4,072,594 stored segments,
7,906,539 directed edges, 250 restrictions and 32,375 tagged barrier nodes.
The spatial R-tree has 4,072,594 entries. The graph has 1,803 weakly connected
components; the largest contains 99.5744% of nodes. The configured Northern
Zone polygon does not cover Lucknow, so Delhi–Lucknow requires another
regional extract.

## Time-dependent guarantees

The search carries UTC arrival times on labels and replays routes with the
same travel-time and exposure evaluators. The sampled visibility model only
reduces a positive road-class/maxspeed-derived base speed, so its maximum-speed
bound remains admissible for the time lower-bound heuristic. Each edge is
evaluated in bounded spatial intervals at the current traversal time. The
approximation is deterministic; FIFO is checked by automated tests. Forecast
gaps remain unavailable to exposure search and are never converted to zero
risk.

## Segment warning bands

With `include_segments=true`, route traversals include predicted visibility,
fog score where supplied, source, valid time, confidence and a severity:

| Severity | Visibility evidence |
|---|---|
| CLEAR | at least 2,000 m |
| MODERATE | 1,000–<2,000 m |
| HIGH | 500–<1,000 m |
| SEVERE | below 500 m |
| UNKNOWN | no usable visibility or risk evidence |

The 1,000 m boundary follows the meteorological fog/mist distinction. The
lower bands are configurable routing policy thresholds, not calibrated crash
probabilities. Missing data is never mapped to CLEAR.

## Navigation sessions

`POST /api/v1/navigation/start` accepts the same user-defined route request as
`/api/v1/optimize-route` and a `simulated` flag. Location updates are sent to
`POST /api/v1/navigation/{session_id}/location`. The server replans from the
latest position only after a five-minute refresh interval, a meaningful
position change, or `force_reroute=true`; it does not recalculate every second
or send the user back over completed geometry. `GET` returns the current plan
and `DELETE` stops the in-memory session. The frontend's browser mode uses
`navigator.geolocation.watchPosition`, requests permission, renders the current
position and posts updates to this endpoint. Its separate simulation mode uses
route geometry only for deterministic development testing. This remains a
polling implementation with in-memory sessions; durable multi-process session
storage and automated browser-GPS testing are not provided.
