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
| `visibility_m` | float, metres, or `None` | Carried; unused until the aggregation is agreed |
| `status` | `"ok"` or any other string | Anything but `"ok"` means unknown exposure |
| `confidence` | float or `None` | Carried; not used or shown |
| `coverage` | str or `None` | Free-text label; not used |

### Provider members

| Member | Required | Behaviour |
|---|---|---|
| `predict_batch(queries)` | yes | Synchronous and thread-safe: one provider serves several concurrent requests. An exception or a wrong-length answer makes the whole batch unknown, never zero. |
| `coverage()` → `(start, end)` | strongly recommended | Aware datetimes. Traversals outside it are `outside_horizon`; no departure outside it is ever recommended. |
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
- In production set `FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=0`. Every synthetic
  request is then refused with 422 `synthetic_exposure_disabled`.

## Decisions needed from the fog team

1. **Exposure semantics.** The placeholder `probability_seconds` multiplies fog
   probability by seconds driven, in "provisional probability-weighted seconds".
   Replace it through `exposure_of` (for example a visibility threshold) and name the units.
2. **Grid and time step**, to set `cell_deg` and `slot_s`, and how the model
   interpolates between them.
3. **Forecast horizon and issue cadence.** Departure windows reach up to 24 h ahead.
4. **Uncertainty.** `FogPrediction.confidence` and `ExposureEstimate.uncertainty`
   exist, but nothing fills or shows them yet. Decide whether and how to show them per route.
5. **Spatial coverage.** Road data currently covers Geofabrik's Northern Zone of
   India. Points the model does not cover should return a status other than `"ok"`.
