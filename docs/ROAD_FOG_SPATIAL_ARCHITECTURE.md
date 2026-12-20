# FogRoute spatial road-fog architecture

## Scope

FogRoute now has a graph-independent scoring service in
`backend/services/graph_fog_scoring.py`. It accepts irregularly spaced,
directed road nodes and edges and returns node and edge risk attributes for a
departure time. The service does not call the station XGBoost model: that model
requires 12 observations from one of six training stations and remains a
station-level baseline.

## Data flow

1. `services/weather_api.py` obtains a batched coordinate forecast from
   Open-Meteo and normalizes it into records with query coordinates, provider
   grid coordinates, UTC valid time, units implied by the field names, source,
   data type and retrieval time.
2. `graph_fog_scoring.py` validates graph IDs and coordinates, calculates edge
   lengths when `length_m` is absent, and calculates travel time from an edge
   travel time, edge speed, vehicle speed, or configured default speed.
3. Every edge is sampled at a configurable maximum geographical spacing. Both
   endpoints are included; node spacing is not used as the sampling interval.
4. Weather requests are batched across unique coordinate/time keys. A provider
   record within one hour of an arrival time is selected for the current
   hourly implementation. Missing records remain explicitly unavailable.
5. The transparent estimator combines the existing fog-favourability heuristic
   with a visibility-risk index when forecast visibility is available. Scores
   are risk indices, not calibrated probabilities.
6. Edge scores are trapezoidally distance-weighted, while maximum risk,
   minimum forecast visibility and the high-risk distance fraction are retained
   separately.

## Time model

UTC is used internally. In graph-wide scoring, no path order is known, so all
nodes use the supplied departure time and every edge is evaluated from that
departure time to its estimated exit time. The `/api/score-route` endpoint
constructs an ordered temporary graph from route coordinates, allowing edge
arrival times to accumulate along the route. Route planning
(`/api/v1/optimize-route` with `open_meteo`) does not call this service: it uses
the same indices on a forecast grid, at each road's expected arrival time.

## Scoring

The existing heuristic supplies fog favourability from humidity, dew-point
depression, wind and cloud cover. Visibility risk is a monotone piecewise index
from forecast visibility: 0 at 10 km or more, 100 at 200 m or less, with
intermediate thresholds at 1, 2 and 5 km. When visibility is unavailable, the
combined score falls back to the fog-favourability index and is marked
`PARTIAL_VISIBILITY` with reduced confidence; no visibility value is invented.

By default:

`combined = 0.45 * fog_favourability + 0.55 * visibility_risk`

Risk categories are LOW, MODERATE, ELEVATED, HIGH and VERY_HIGH. These labels
are operational categories, not probabilities.

## Components and extension points

- METAR ingestion and the station XGBoost baseline remain under
  `backend/data_pipeline/` and `backend/models/fog_predictor.py`.
- Open-Meteo is the current coordinate forecast provider.
- `weather_provider` is injectable in `score_road_graph`, so IMD, ERA5-backed
  historical records, or satellite-enriched providers can be added without
  changing graph scoring.
- Satellite and IMD records are not silently synthesized by the current
  provider.

