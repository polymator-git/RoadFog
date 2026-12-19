# Fog prediction interface (routing engine)

For the fog prediction team. The routing engine never imports the fog model.
The model is wrapped as a `FogPredictionProvider`, and the routing side's
`PredictionExposureEvaluator` decides where and when to query it, batches and
caches the answers, and turns them into exposure for each stretch of road.

Exposure is an uncalibrated comparison score. It is never a probability of fog
or of an accident, and no route is described as safe.

Code: `backend/pathfinding/forecast.py` (types), `backend/pathfinding/prediction.py`
(adapter and `MockFogProvider`), `backend/pathfinding/api.py` (registration).

## Contract

### Query: `PredictionQuery`

| Field | Type, units | Notes |
|---|---|---|
| `lat`, `lon` | float, WGS84 decimal degrees | Centre of a lattice cell, not the raw road point |
| `time` | timezone-aware `datetime`, UTC | Start of a time slot, moved into `coverage()` if the slot starts before it |

### Answer: one `FogPrediction` per query, same order and length

| Field | Type, units | Used today |
|---|---|---|
| `valid_time` | aware `datetime` | Required |
| `source` | str | Required; shown as provenance |
| `probability` | float in [0, 1], or `None` | Yes. `None` makes the stretch's exposure unknown |
| `risk_score` | float in [0, 100], or `None` | A heuristic index; never read as a probability |
| `visibility_m` | float, metres ≥ 0, or `None` | Yes: exposure and speeds of `open_meteo` |
| `status` | `"ok"` or any other string | Anything but `"ok"` means unknown exposure |
| `confidence` | float or `None` | Carried; not used or shown |
| `coverage` | str or `None` | Free-text label; not used |

### Provider members

| Member | Required | Behaviour |
|---|---|---|
| `predict_batch(queries)` | yes | Synchronous and thread-safe: one provider serves several concurrent requests. An exception or a wrong-length answer makes the whole batch unknown, never zero. |
| `coverage()` → `(start, end)` | strongly recommended | Aware datetimes. Traversals outside it are `outside_horizon`; no departure outside it is ever recommended. |
| `prefetch(points, start, end)` | if predictions come over the network | Called once per corridor before any search, so that no search waits on a download. |
| `source`, `version` | recommended | Shown in responses as `prediction:<source>@<version>`. |
| `synthetic` | only for mocks | `True` marks test/demo data; every response using it is flagged (below). |

## Resolution and batching

Queries are snapped to a lattice so nearby roads and times share one prediction:

- space: cells of `cell_deg` = 0.005° (about 550 m north–south), queried at the cell centre;
- time: slots of `slot_s` = 900 s, queried at the slot start (clamped into coverage);
- each road edge is sampled every 250 m at its predicted traversal time.

Both lattice settings are per model and should match the model's real grid
and time step. A cache miss fetches a block of 8 × 8 cells × 8 slots, which is
512 queries in one call. Measured with the mock provider on real corridors:

| Request | Calls | Points |
|---|---|---|
| Panipat–Karnal (36 km) | 18 | 9,216 |
| same, 3 h departure window | 29 | 14,848 |
| Delhi–Chandigarh (250 km) | 166 | 84,544 |

Each call blocks a running search. Serve predictions from an in-memory field
loaded once per model run, not a network round-trip per call. The adapter's
cache lasts one request; caching across requests by model run is the
provider's job.

## Missing data

Unknown, failed or out-of-coverage predictions make that traversal's exposure
unknown, never zero. A route with unknown exposure is not ranked on exposure
(`objective.rankable: false`). When no route is rankable, `recommended` is `null`.

## Registering the model

```python
from pathfinding.api import register_exposure_model
from pathfinding.prediction import PredictionExposureEvaluator

PROVIDER = FogModelProvider(...)  # predict_batch, coverage, source, version

def fog_model(spec, start):
    # A new evaluator per request (its cache is not locked); share the provider.
    return PredictionExposureEvaluator(PROVIDER, cell_deg=0.005, slot_s=900,
                                       exposure_of=..., units="...")

register_exposure_model("fog_v1", fog_model, synthetic=False)
```

Register it at startup, for example in `backend/main.py`. Then either requests
send `"exposure": {"model": "fog_v1"}`, or the server sets
`FOGROUTE_DEFAULT_EXPOSURE_MODEL=fog_v1`.

## Synthetic data can never pass as a forecast

- The built-in models `synthetic` and `mock_provider` are registered as synthetic.
- `SyntheticFogExposure` and `MockFogProvider` declare `synthetic = True`. A
  model registered with `synthetic=False` that returns one of them is still
  flagged, and the server logs a warning.
- Flagged responses carry `synthetic_exposure: true`, `exposure.synthetic: true`
  on every route, `provenance.exposure.synthetic: true` and a warning.
- Unless `FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=1` is set, every synthetic request
  is refused with 422 `synthetic_exposure_disabled`.

## The `open_meteo` model

`backend/pathfinding/environment.py`, registered by `main.py`. A real weather
forecast, scored with the fog team's heuristic indices. It is not the trained
XGBoost model (see below) and not a calibrated fog probability.

| Aspect | Behaviour |
|---|---|
| Grid | 0.1° cells (`FOGROUTE_FORECAST_CELL_DEG`); the weather model's own grid here is about 0.07° × 0.10° |
| Time | The forecast hour nearest to the expected arrival, in half-hour slots; nothing is interpolated |
| Coverage | Today 00:00 UTC to 7 days ahead |
| Network | Downloaded before the search, never during it: up to 100 places per HTTP request, only places not already stored, shared by all requests and processes, and reused until the weather model has run again. See "Weather forecasts" in `docs/routing-deployment.md` |
| Outage | Exposure unknown and no recommendation. A forecast of an earlier run stays in use for up to 12 hours and is reported as stale; it is shown, but no route or departure time is recommended by it; failed downloads are retried after a minute. The same holds when the call budget is used up |
| Exposure | `visibility` (default): visibility index / 100 × seconds; 0 at 10 km or more, 1 at 200 m or less. `combined` (`FOGROUTE_FOG_INDEX`): 45% favourability + 55% visibility; about 0.1 even in clear, calm air |
| Speeds | Free flow × 0.30 below 200 m, 0.40 below 500 m, 0.55 below 1 km, 0.70 below 2 km, 0.85 below 5 km. Uncalibrated. `FOGROUTE_VISIBILITY_SPEEDS=0` turns this off |
| Satellite | Optional INSAT product (`FOGROUTE_INSAT_*`), blended only into the `combined` index, within one hour and about 11 km of the observation. Not validated on a live MOSDAC file |

Light haze nearly everywhere makes many routes almost equal. With a loaded
forecast, the balanced route may therefore cost up to 1% more than the best one,
the lowest-exposure route 5% and alternatives 10%, and each search has a label
cap. Responses mark such routes `approximate`.

## The station model

`GET /api/predict-station/{station}` runs the trained XGBoost classifier: low
visibility (below 1,000 m) 30 minutes ahead at one of its METAR stations, from
the last six hours of observations (`FOGROUTE_METAR_CSV`). It cannot score a road
or a later arrival time, so routing does not use it. It was trained with class
weights and not recalibrated, so its output ranks situations and is higher than
the real frequency (`probability_calibrated: false`).

## Open decisions

1. **Exposure index.** Whether `visibility`, `combined` or a validated model
   should drive routing.
2. **Exposure scale.** Exposure is normalised by the fastest route's exposure,
   so on a hazy day a little haze weighs as much as dense fog on a foggy one. A
   fixed reference (`preferences.exposure_ref`) would change that.
3. **Speed factors.** They need calibration. Slower driving also lengthens
   exposure, which is seconds in fog, so low visibility counts twice on purpose.
4. **Uncertainty.** No confidence is filled in, because nothing measures one yet.
