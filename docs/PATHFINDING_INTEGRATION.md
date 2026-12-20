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

The typed directed-multigraph engine is under `backend/pathfinding/`. It is
mounted at `/api/v1/optimize-route` and keeps graph loading, search, exposure
evaluation and route reconstruction separate. Requests are served by
`time_dependent_astar`; `algorithm="astar"` and `"time_dependent"` are accepted
as aliases of it. Dijkstra and static A* exist in `pathfinding/search/static.py`
as baselines and test oracles, and are not selectable through the API.

The real Open-Meteo adapter, `open_meteo`, is the default. Synthetic fog must be
asked for with `exposure.model="synthetic"` and is clearly marked in responses. Exposure is a heuristic index times seconds driven, never a
calibrated fog probability. Forecast visibility also reduces speeds through
configurable monotonic factors, so arrival times follow from the forecast.
Missing forecast data makes exposure unavailable; it is not treated as safe.
Details: `docs/fog-prediction-interface.md`.

## Regional road store

`backend/pathfinding/regions.toml` lists two regions: `india`, the whole country,
and `india-northern`, Geofabrik's Northern Zone, which is quick to build. Trips
inside both use the smaller one. Build a region with:

```bash
cd backend && python -m pathfinding.ingest india
```

The command downloads the PBF and boundary into `FOGROUTE_DATA_DIR/datasets`
(default: `$XDG_DATA_HOME/fogroute/datasets`) and writes
`FOGROUTE_DATA_DIR/stores/<region>.v2.sqlite`. Roads are cut into blocks of
0.05° cells, with coarser levels that hold only bigger roads, joined across side
roads, for the middle of long trips. Turn restrictions are shared by all blocks.
`RegionRegistry` selects a built store covering both endpoints, and
`RegionalGraphProvider.corridor` loads a straight-line corridor from it.

Every road knows which connected part of the network it is on. Two places on
different parts get `no_road_connection` without a search. Snapping looks 250 m
around a place, or up to 1 km if the roads found there join nothing.

A store is published only if its main roads are connected (`min_connected`) and
its blocks can be read back. On the extract of 2026-12-18, `india` has
22,634,974 stretches and 44,114,982 directed edges, and 98.9% of the length of
its main roads is on one network.

## Time-dependent guarantees

The search carries UTC arrival times on labels and replays routes with the
same travel-time and exposure evaluators. `VisibilityTravelTime` only reduces a
positive free-flow speed. Speeds are constant within one forecast cell and half
hour, and a traversal is integrated exactly through those pieces, so entering a
road later never means leaving it earlier (FIFO), without sampling or an
envelope. Lower bounds use the loaded forecast
(`pathfinding/search/forecast_bound.py`) and remain admissible; tests compare the
search with an exhaustive oracle. Forecast gaps remain unavailable to exposure
search and are never converted to zero risk.

## Segment warning bands

With `include_segments=true`, route traversals include predicted visibility,
fog score where supplied, source, valid time and a severity:

| Severity | Visibility evidence |
|---|---|
| CLEAR | at least 2,000 m |
| MODERATE | 1,000–<2,000 m |
| HIGH | 500–<1,000 m |
| SEVERE | below 500 m |
| UNKNOWN | no visibility forecast |

The 1,000 m boundary follows the meteorological fog/mist distinction. The
lower bands are configurable routing policy thresholds, not calibrated crash
probabilities. Missing data is never mapped to CLEAR.

## Navigation sessions

`POST /api/v1/navigation/start` takes the trip's route request (`route`, as for
`/api/v1/optimize-route`), `simulated` (true for positions that do not come
from a receiver; every answer repeats it), `follow` (optional `[[lat, lon], ...]`
of the route the user already chose, 2 to 50,000 points: the session follows
it without planning; points off the globe are refused with 422 `invalid_follow`)
and `refresh_forecast` (replan every five minutes for a newer forecast; the web
app sends `false`, since each replan is a full search).

Positions go to `POST /api/v1/navigation/{session_id}/location` with
`timestamp` and, from a receiver, `accuracy_m` (the Geolocation API's 68 %
radius), `heading_deg` and `speed_mps`. GPS wanders, so leaving the road needs
confirmation before a replan:

- a fix counts as off the road beyond `max(50 m, 2.5 × accuracy_m)` from the
  followed line (250 m when no accuracy is given);
- three such fixes in a row, spanning at least 10 s, confirm it; one fix back
  on the road clears the count;
- fixes less accurate than 100 m decide nothing (`reason: poor_accuracy`);
- after a replan attempt, successful or not (a timeout or refusal included),
  the next one waits 15 s.

A confirmed departure, `force_reroute=true` or a due forecast refresh replans
from the reported position; the new plan's recommended route is followed from
then on. The answer carries `rerouted`, `reason` (`on_route`,
`off_route_unconfirmed`, `off_route_retry_pending`, `poor_accuracy`,
`off_route`, `forced`, `forecast_refresh`, `replan_failed: …`,
`replan_in_progress`, `out_of_order_position`, and
`refresh_interval_not_reached` when there is no route line to check against),
`off_route_fixes`, `distance_from_route_m`,
`off_route_threshold_m`, and `remaining_route`: for a session started with
`follow`, the new plan only in the answer that reroutes and `null` otherwise
(the client keeps its own copy); without `follow`, the current plan in every
answer. A replan that is refused or times out returns that error (for example
422 or 504) and keeps the last route; so does a plan that finds no route
(`replan_failed: …`). Positions older than the last one are ignored. `GET` returns the session and `DELETE` ends it. Sessions expire
after two hours without contact, and at most 200 exist per process. They are
held in memory: several workers would need sticky sessions or shared storage,
and a restarted task loses them (the web app then opens a new one on the route
it is following).

The web app (`frontend/src/lib/navController.ts`) works out progress (distance
and time left, current and next road names, forecast band where the vehicle
is) on the device from the route it already has, and sends a position only
every 10 s and 100 m on the road (at least every 30 s), every 3 s while the
position looks off the line, and never one less accurate than 100 m. Real
positions come from `navigator.geolocation.watchPosition` (high accuracy,
positions up to 2 s old, 20 s timeout); the separate simulated mode drives the
route at the plan's speeds times 1–60 and is labelled SIMULATED on the map and
in the panel. There are no voice prompts or turn-by-turn instructions.
