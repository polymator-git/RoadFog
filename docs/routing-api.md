# Routing API

For the frontend team. The routing engine is mounted next to the prototype
endpoints in `backend/main.py`, which are unchanged. The interactive schema
is at `/docs` on a running server.

```sh
cd backend && uvicorn main:app --port 8000
curl -s -X POST http://127.0.0.1:8000/api/v1/optimize-route \
  -H 'content-type: application/json' -d @request.json
```

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/optimize-route` | Route alternatives and, given a window, the best departure time |
| `GET /api/v1/forecast/field` | Hourly cloud cover and fog for a map area (see below) |
| `POST /api/v1/routing/prewarm` | Load and cache the road graph for `{origin, destination}` ahead of requests |
| `POST /api/v1/navigation/start`, `POST …/{session_id}/location`, `GET`/`DELETE …/{session_id}` | Follow a chosen route and replan from reported GPS positions once leaving it is confirmed (see `PATHFINDING_INTEGRATION.md`, "Navigation sessions") |
| `GET /api/v1/routing/status` | Regions, storage health, exposure models, plan slots, cache counters, weather calls used and allowed (`weather_calls`; no filesystem paths) |

## Conventions

- Coordinates: `{lat, lon}` in WGS84 degrees. Route `geometry` is a list of
  `[lat, lon]` pairs, which Leaflet accepts directly. This is not GeoJSON order.
- Times: ISO 8601 with an offset. Request times must carry one. Response times
  are in `timezone` (default: the region's, `Asia/Kolkata`).
- Durations are in seconds and distances in metres, unless a field name says minutes.
- Exposure is an uncalibrated comparison score, not a probability. Always show
  `warnings` and `disclaimer`, and never call a route safe.
- When `synthetic_exposure` is `true`, the fog data is a test mock: label it as such.

## Request

| Field | Default | Range, meaning |
|---|---|---|
| `origin`, `destination` | required | Both inside one built region |
| `departure_time` | now | Earliest departure |
| `latest_departure` | none | Makes a departure window, at most 24 h; needs `departure_time` |
| `arrival_deadline` | none | Hard limit on arrival |
| `timezone` | region's | IANA zone for response times |
| `preferences.time_weight` | 1 | 0–100; weights must not all be 0 |
| `preferences.distance_weight` | 0 | 0–100 |
| `preferences.exposure_weight` | 1 | 0–100 |
| `preferences.max_extra_ratio` | 0.25 | 0–3: extra drive time allowed over the fastest route, as a fraction. A detour limit (this or the next) is required |
| `preferences.max_extra_minutes` | none | 0–600 |
| `preferences.wait_weight` | 1 | 0–10: cost of a minute waiting to leave, relative to a minute driving |
| `preferences.exposure_ref` | fastest route's exposure | Scale of the exposure term |
| `vehicle` | `{"mode": "motorcar"}` | `mode`: motorcar, motorcycle, hgv, bus; optional `height_m`, `width_m`, `length_m`, `weight_t` |
| `closures` | `[]` | Up to 50 `{way_ids, node_ids, start, end, reason}` (OSM ids) |
| `algorithm` | `time_dependent_astar` | Also `astar`, `time_dependent`: aliases of the same search |
| `exposure.model` | server default | `open_meteo` (real forecast), or the mocks `synthetic` and `mock_provider` |
| `exposure.patches` | `[]` | Mocks only: up to 100 `{lat, lon, radius_m, intensity 0–1, start, end}` |
| `exposure.coverage_hours` | unbounded | Mocks only: forecast valid this long after the earliest departure |
| `options.alternatives` | 2 | 0–5 extra diverse routes |
| `options.max_routes` | none | 1–10: most routes to return. The best-scoring and the fastest stay, then those on different roads |
| `options.pareto` | false | Also search a bounded Pareto set (slower) |
| `options.time_budget_s` | 30 | 1–120 |
| `options.time_resolution_s` | 60 (300 with `open_meteo`) | 0–900 arrival-time bucket; 0 is exact but slower |
| `options.departure_step_minutes` | 30 | 5–180 coarse departure grid |
| `options.departure_refine_minutes` | 5 | 1–60 finest refinement |
| `options.max_departure_searches` | 6 | 0–20 |
| `options.include_geometry` | true | Polyline per route |
| `options.include_segments` | false | Per-edge timing and exposure (large) |

Example: Panipat to Karnal, with one synthetic fog patch:

```json
{
  "origin": {"lat": 29.39, "lon": 76.97},
  "destination": {"lat": 29.69, "lon": 76.99},
  "departure_time": "2026-12-20T06:00:00+05:30",
  "preferences": {"time_weight": 1, "exposure_weight": 1, "max_extra_ratio": 0.25},
  "exposure": {
    "model": "synthetic",
    "patches": [{"lat": 29.53, "lon": 76.98, "radius_m": 6000, "intensity": 0.9,
                 "start": "2026-12-20T05:00:00+05:30", "end": "2026-12-20T07:30:00+05:30"}],
    "coverage_hours": 12
  },
  "options": {"alternatives": 2, "include_geometry": true, "include_segments": true}
}
```

For a departure window, add `"latest_departure": "2026-12-20T09:00:00+05:30"`.
With `"wait_weight": 0.2` the engine then recommends leaving at 07:22, after the
fog clears. At the default `wait_weight` of 1, leaving at 06:00 wins, because a
wait of about 80 minutes costs more than the fog it avoids.

## Response (200)

Recorded from the Northern India store, with geometry and segments cut to their first entries:

```json
{
  "api_version": "1",
  "status": "ok",
  "synthetic_exposure": true,
  "region": "india-northern",
  "timezone": "Asia/Kolkata",
  "requested_departure": "2026-12-20T06:00:00+05:30",
  "departure": "2026-12-20T06:00:00+05:30",
  "recommended": "r0",
  "routes": [
    {
      "id": "r0",
      "roles": ["fastest", "lowest_exposure", "balanced"],
      "explanation": "fastest + lowest_exposure + balanced: fastest feasible route (baseline); exposure 647 synthetic fog-seconds; approximate search",
      "departure": "2026-12-20T06:00:00+05:30",
      "arrival": "2026-12-20T06:36:17.663136+05:30",
      "wait_s": 0.0,
      "drive_s": 2177.7,
      "total_s": 2177.7,
      "length_m": 35915.9,
      "exposure": {"value": 647.45, "status": "ok", "units": "synthetic fog-seconds", "synthetic": true},
      "objective": {"value": 2.0, "time": 1.0, "distance": 0.0, "exposure": 1.0, "rankable": true},
      "approximate": true,
      "valid": true,
      "edges": 174,
      "geometry": [[29.389864, 76.970005], [29.38986, 76.969868]],
      "segments": [
        {"edge": [2648194252, 8481859905, 0], "way_ids": [259412578], "road_class": "residential",
         "name": null, "entry": "2026-12-20T06:00:00+05:30", "exit": "2026-12-20T06:00:12.201767+05:30",
         "length_m": 67.8, "duration_s": 12.2, "exposure": 0.0, "exposure_status": "ok", "geometry_start": 0}
      ]
    }
  ],
  "departure_optimisation": null,
  "rejected": [
    {"role": "shortest", "reason": "83% overlap with fastest/lowest_exposure/balanced"},
    {"role": "alternative", "reason": "dominated by fastest/lowest_exposure/balanced"},
    {"role": "alternative", "reason": "85% overlap with fastest/lowest_exposure/balanced"}
  ],
  "scales": {"time_s": 2177.7, "distance_m": 35915.9, "exposure": 647.5},
  "horizon_s": 2722.1,
  "provenance": {
    "engine": "fogroute-pathfinding/0.8",
    "graph": {"source": "OpenStreetMap (https://download.geofabrik.de/asia/india/northern-zone-latest.osm.pbf)",
              "region": "india-northern", "osm_timestamp": "2026-12-16T21:21:18Z",
              "built_at": "2026-12-17T21:26:48.944798+00:00"},
    "corridor": {"buffer_ratio": 0.15, "min_buffer_m": 5000.0, "max_rank": 4, "endpoint_radius_m": 5000.0,
                 "buffer_m": 5012.2, "segments": 39440},
    "travel_time": "free_flow_estimate",
    "exposure": {"model": "synthetic", "source": "synthetic-mock", "units": "synthetic fog-seconds",
                 "synthetic": true}
  },
  "graph": {"edges": 75376, "nodes": 28740, "expansion_level": 0, "cache_hit": false, "load_s": 0.918},
  "timings": {"graph_s": 1.744, "alternatives_s": 3.533, "total_s": 5.28},
  "warnings": [
    "approximate: some candidates come from time-bucketed or truncated searches",
    "candidates come from weighted searches; not every Pareto-optimal route is guaranteed",
    "conditional and via-way turn restrictions are not enforced",
    "no live closure or traffic data",
    "search is limited to a corridor around the straight line",
    "exposure is SYNTHETIC test data, not a forecast"
  ],
  "disclaimer": "Advisory comparison of predicted fog exposure. Exposure is an uncalibrated score, not a probability of fog or of an accident; no route is guaranteed safe. ETAs are free-flow estimates without live traffic or closures."
}
```

| Field | Meaning |
|---|---|
| `status` | `ok`, or a reason such as `no_road_connection` (the places are on separate road networks, such as an island and the mainland), `origin_snap_failed` or `destination_snap_failed` (no road for this vehicle within 250 m; if the roads there join nothing, the nearest one within 1 km that does is used, and `warnings` say so), `no_route`, or `timeout` (time budget spent before any route was found); then `routes` is empty and `warnings` explain |
| `synthetic_exposure` | `true` when exposure comes from mock data, not a forecast |
| `recommended` | Id of the route with the lowest objective among rankable routes; `null` when none is rankable (for example, unknown exposure, or a `stale` forecast) |
| `routes[].roles` | `fastest`, `lowest_exposure`, `balanced`, `shortest`, `alternative`, `pareto`; one route can hold several. `leave_now` is the same trip without waiting, for comparison, and is never recommended |
| `routes[].vs_fastest` | On every route but the fastest: `extra_drive_s`, `extra_m`, `arrival_change_s`, `exposure_change`, `exposure_change_ratio` |
| `routes[].vs_recommended` | On every route but the recommended one: `extra_drive_s`, `extra_m`, `exposure_change`, `exposure_change_ratio`, `shared_road_ratio` (share of the shorter route's length on the same roads) |
| `choices` | How many routes on different roads were `wanted` and `found` (the recommended one included). With fewer, `reason` is `detour_limit` (then `next_extra_s` is the extra driving the next different road takes), `similar_only`, `no_other_road` or `time`, and `message` says it as a sentence |
| `coverage` | `roads` (`status`: `connected` or the reason there is no route; `region`, `osm_timestamp`) and `forecast` (`status`: `full`, `partial`, `none`, `not_loaded` or `synthetic`, for the recommended or else the first route; `unknown_m`, `grid_deg`, `valid_to`). One says nothing about the other |
| `recommendation` | `route` (as `recommended`), `reasons` and `cautions` as sentences, `versus_fastest` (extra time and distance, exposure avoided; `null` when the fastest route is recommended), `departure` (whether leaving later is better, and by how much), `search` (`exact`, `proven_gap`, `time_buckets_s`, `departures_complete`) and `unknown_m`, the length without a forecast |
| `forecast` | `null` for synthetic exposure. Otherwise `provider`, `weather_model`, `retrieved_at`, `age_s`, `model_run` (start of the weather model run, the oldest part counts), `stale` (a newer forecast could not be loaded), `missing_share`, `problem` (`null`, or `reason`: `quota_exhausted`, `service_unavailable` or `cache_unavailable`, and `retry_at`), `valid_from` and `valid_to` |
| `routes[].fog_stretches` | The route as consecutive stretches of one `level` (`none`, `light`, `moderate`, `dense`, `unknown`): `start` and `end` coordinates, `start_m`, `end_m`, `entry`, `exit`, `duration_s`, `exposure`, `minimum_visibility_m`, `source`, `data_status` (`current`, `stale`, `unavailable`, `synthetic`) and `geometry_start`. `none` means no fog is predicted, not that the road is safe. `confidence` appears only if the model supplies one |
| `routes[].exposure.status` | `ok`, `unavailable` or `outside_horizon`; `value` is `null` unless `ok` |
| `routes[].fog_summary` | With point forecasts (`open_meteo`, `station_model`, `demo_scenario`): `minimum_visibility_m`, `worst_band`, `low_visibility_s` (under 1 km), `dense_fog_s` (under 200 m), `unknown_s`, `peak_fog_risk_rate`, `first_low_visibility` {`after_s`, `after_m`, `visibility_m`, `band`, `at`}, `low_visibility_segments`, `unknown_segments`. Segments then also carry `predicted_visibility_m`, `visibility_band` (see [fog-routing.md](fog-routing.md)), `fog_risk_rate`, `fog_probability` (station model only), `effective_speed_kmh`, `fog_score`, `data_source` and `data_valid_time` |
| `routes[].fog_delay_s` | Seconds the forecast fog adds to the drive by slowing it (drive time minus the same route at free flow); 0 when nothing is slowed. Segments carry `free_flow_s`, and `effective_speed_kmh` is the speed actually assumed. `provenance.speed_model` names the speed model and its parameters (`model`: `stopping_sight_distance` with `reaction_s`, `friction`, `min_kph`, or `factor_table` with `factors`; and `fog_risk_basis`: `distance` or `time`); see [fog-routing.md](fog-routing.md), "Speeds" |
| `routes[].cost_breakdown` | Each objective term in equivalent seconds of driving: `time_s`, `distance_s`, `fog_s`, `total_s`, `fog_weight` (λ = exposure_weight / time_weight) |
| `routes[].vs_recommended` | Adds `extra_cost_s` and `break_even_fog_weight`: the λ at which this route and the recommended one cost the same |
| `objective` | `formula`, `fog_weight`, the weights, `fog_risk_on_time_scale`, and the `visibility_scale` (bands, colours, severity anchors) |
| `weight_sensitivity` | Which route wins at λ = 0, 0.25, 0.5, 1, 2, 5, 10; exact for the routes returned, since cost is linear in λ |
| `scenario` | Only with `exposure.model = "demo_scenario"`: the simulated scenario (`simulated: true`), its fog patches and whether fog was frozen at departure. Scenarios are listed by `GET /api/v1/demo/scenarios` |
| `provenance.travel_time` | `free_flow_estimate`, or `visibility_adjusted_free_flow` when forecast visibility slows traffic |
| `routes[].approximate` | From a time-bucketed or truncated search |
| `departure_optimisation` | `null` without a window; otherwise `status` (`ok`, `no_forecast`, …), `best`, `leave_now`, every examined `options` entry, the non-dominated `frontier`, and `stats` |
| `rejected` | Candidates dropped, with the reason |
| `scales` | Reference time, distance and exposure that normalise `objective` |
| `graph`, `timings` | Diagnostics |

An `alternative` runs on roads of its own: it shares at most 80% of its length
with any route before it. It may be slower, longer and foggier than the
recommended route; `vs_recommended` says by how much.

When no route within the limits has a forecast, departure times cannot be
compared: `departure_optimisation.status` is `no_forecast`, and the routes leave
at the requested time with unknown exposure and no recommendation. With a forecast that
is out of date (`forecast.stale`) the status is `outdated_forecast`: the old fog is still
shown, but neither a route nor a departure time is chosen by it.

## Forecast field

`GET /api/v1/forecast/field?south=&west=&north=&east=&start=&end=` returns hourly
frames on a regular grid, for drawing clouds and fog on a map. At most 48 hours
and 400 grid cells; the step (`grid.step_deg`: 0.25, 0.5, 1 or 2) grows with the area.
It shows forecasts that route searches have already loaded, for one place in each cell, and never
downloads any, so coverage follows the searched corridors and `partial` is the usual status.

| Field | Meaning |
|---|---|
| `status` | `ok`, `partial` (some cells or hours have no forecast) or `unavailable` |
| `provider`, `retrieved_at`, `model_run`, `stale` | Source, age, and whether a newer forecast could not be loaded |
| `valid_from`, `valid_to` | Period the frames cover |
| `fog_coverage` | Share of cells and hours with a fog value |
| `classes` | The fog classes of `fog_stretches`: `level`, and `from_index`, the lowest `fog_index` in it |
| `frames[]` | Per hour `valid_time`, and one value per cell of `cloud_cover_percent`, `visibility_m` and `fog_index`. `null` means no forecast, not clear: leave those cells blank |

## Errors

| HTTP | Body | When |
|---|---|---|
| 422 | `{"detail": [{"type", "loc", "msg", "input"}]}` | Schema validation (FastAPI's list form) |
| 422 | `{"detail": {"code", "message"}}` | `outside_coverage`, `graph_too_large`, `invalid_request`, `unknown_exposure_model`, `synthetic_exposure_disabled` |

`graph_too_large` with `"reason": "trip_too_long"` also carries `distance_km` and `limit_km`: trips longer than `FOGROUTE_MAX_TRIP_KM` (default 1,000 km in a straight line) are refused before any work, on `/optimize-route`, `/routing/prewarm` and navigation. See docs/fog-routing.md, "Trip size limit".
| 503 | `{"detail": {"code": "storage_unavailable", "message"}}` | Road data storage is unavailable |
| 504 | `{"detail": {"code": "timeout", "message"}}` | No answer within `time_budget_s` + 10 s, queueing included |

```json
{"detail": {"code": "outside_coverage",
            "message": "no built region covers both origin and destination (built: india-northern)"}}
```

## Latency

Measured with `python -m benchmarks.fresh_search` on a laptop with 12 threads: the web
app's request (three-hour departure window, 45 minutes of detour, three routes)
with the `open_meteo` forecast, and a store the system has read before. Seconds:

| Trip | New corridor: fastest route known | New corridor: full answer | Repeat |
|---|---|---|---|
| Delhi–Chandigarh, 250 km | 2.1 | 3.6 | 2.5 |
| Delhi–Ludhiana, 320 km | 2.3 | 5.2 | 2.3 |
| Bikaner–Amritsar, 480 km | 2.1 | 4.0 | 1.6 |
| Mumbai–Pune, 150 km | 1.8 | 2.2 | 0.5 |
| Bengaluru–Mysuru, 140 km | 2.3 | 3.5 | 1.4 |
| Delhi–Bengaluru, 2,090 km | 6.6 | 14.4 | 8.5 |

Trips of many hours through fog are the slowest: Delhi–Bengaluru through a
made-up foggy night took 23–26 s. There a search ends once its route is proven to
be within 3% of the best one (or within 1% of the fastest route's exposure).

A new corridor has to download its forecast, which takes 1–3 s and varies with
the service; it starts while the roads are being read. Further routes take about
half a second, so the answer comes in one piece. `timings` in each answer has
the stages: `graph_s` (with `forecast_s` in it), `first_route_s`, `departure_s`,
`alternatives_s`, `total_s`.

Call `POST /api/v1/routing/prewarm` when the user picks endpoints (with
`departure_time` it loads the forecast too),
and set the client timeout to at least `time_budget_s` + 10 s.
