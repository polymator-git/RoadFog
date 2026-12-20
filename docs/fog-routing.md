# Fog in routing: visibility scale, cost function, map colours and demo scenarios

This note documents how FogRoute turns a fog forecast into a route choice and a
map, what changed in December 2026, and why. Code references are relative to
`backend/` and `frontend/src/`.

## 1. Why the map showed "light fog" everywhere

The deployed server routes with `station_model`: the XGBoost station model
(P(visibility < 1 km within 30 min), near METAR stations) with Open-Meteo as
the fallback wherever no station answers. On 20 December 2026, with a minimum
forecast visibility of 4.7 km along Delhi → Chandigarh, the app still drew the
whole 253 km route as one "light fog" stretch. Investigation found four causes,
none of them in the weather data:

| Cause | Where | Effect |
| --- | --- | --- |
| Exposure used the **combined weather index**, whose clear-air floor is 11–16 out of 100 (humidity, wind and cloud terms never reach zero) | `environment.register_station_model` hard-coded `"combined"` | Every second of driving accrued ~0.11–0.16 "fog-seconds", even in clear air |
| The display threshold for "light" was 0.05 of the densest rate | `frontend/lib/journey.ts levelOf`, `explain.LEVELS` | 0.13 > 0.05, so every road was "light" |
| Exposure scaled by the **fastest route's own exposure** (`R_ref`) | `costs.py`, `alternatives.py`, `departure.py` | Units changed per trip; with exposure ∝ time, the fog term only duplicated the time term |
| Three different scales | `api.visibility_band` (SEVERE/HIGH/MODERATE/CLEAR), `explain.LEVELS` (rate-based), `forecast_field.CLASSES` (index-based) | Map, text and area layer could disagree |

None of these was a calibration, interpolation or freshness problem: the
forecast visibilities were right (4.3–20 km). The scoring and the display
mapping turned clear air into fog.

## 2. The visibility scale (one scale everywhere)

`backend/pathfinding/visibility.py` is the single source; the API sends it as
`objective.visibility_scale` and `forecast/field.visibility_scale`, and
`frontend/src/lib/visibility.ts` mirrors it.

| Band | Visibility | Colour (light map) | Basis |
| --- | --- | --- | --- |
| `clear` — good visibility | ≥ 1000 m | green `#2e9e48` | WMO: fog is visibility below 1 km |
| `shallow` — shallow fog | 500–999 m | yellow `#f2c230` | IMD fog category "shallow" |
| `moderate` — moderate fog | 200–499 m | orange `#f08a24` | IMD "moderate" |
| `dense` — dense fog | 50–199 m | red `#d7301f` | IMD "dense" |
| `very_dense` — very dense fog | < 50 m | dark red `#7f0000` | IMD "very dense" |

The fog bands also darken step by step (tested in `tests/colours.test.ts`)
and widen on the map, so they never depend on hue alone. Red and dark red are
also drawn with a glow so the worst stretches are seen first.

**Station-model answers have no visibility.** The model predicts only
P(visibility < 1 km). Such a segment is shown as `shallow` when p ≥ 0.5 (fog
likely, density unknown) and `clear` otherwise, with the probability in the
segment's `fog_probability` and the popup. It is never shown as moderate or
dense, because the model cannot say so. In practice the station model answers
only near a station and within its 30-minute horizon; the rest of a long
route uses the Open-Meteo visibility.

## 3. The cost function

### Old

```
J = w_T · T / T_ref + w_D · D / D_ref + w_R · R / R_ref
R = Σ risk_score/100 · seconds            (combined weather index)
R_ref = R of the fastest route (1.0 if zero)
```

`R_ref` made the fog term's size depend on the trip: if the fastest route had
a little haze, a few haze-seconds elsewhere looked large, and with dense fog
everywhere a huge fog total looked like "1.0". With the combined index's floor,
`R` grew with driving time, so the fog term mostly repeated the time term.

### New

```
J · T_ref = time + λ · fog-risk time          λ = w_R / w_T
fog-risk time = Σ severity(visibility at the segment, at the time it is driven) · seconds
```

`severity(v)` is fog-risk seconds per second driven, interpolated linearly in
log(visibility) between these anchors, and capped:

| visibility | ≥ 1000 m | 500 m | 200 m | ≤ 50 m |
| --- | --- | --- | --- | --- |
| severity | 0 | 0.25 | 1 | 3 |

So one minute in 200 m fog costs as much as one extra minute of driving at
λ = 1, and a minute in 50 m fog as three. Clear air costs nothing, which is
what makes the fastest route win when there is no fog, and what lets fog
change the answer only where fog is.

- **Weighted sum, on purpose.** Time and fog-risk now share a unit (seconds),
  so the sum is readable ("the fog costs 30 min, the detour 17 min") and the
  decision is linear in λ. That is what gives an exact break-even weight
  (`vs_recommended.break_even_fog_weight`) and the sensitivity table
  (`weight_sensitivity`, λ ∈ {0, 0.25, 0.5, 1, 2, 5, 10}).
- **How λ is chosen.** The user picks a priority: Fastest ×0, Mostly time ×0.5,
  Balanced ×1 (default), Mostly less fog ×2, Least fog ×5. A detour limit
  (default 45 min) bounds what any weight can buy.
- **Time-dependent.** Each segment is priced with the forecast for the moment
  the vehicle reaches it (labels in `search/time_dependent.py` carry exact
  arrival times), not the conditions at departure. Scenario C shows the
  difference.
- **Heuristic and admissibility.** A* uses a reverse Dijkstra over free-flow
  time with fog counted as 0 (`search/`), which never overestimates because
  severity ≥ 0 and free-flow time is a lower bound on travel time. The
  forecast-aware bound (`search/forecast_bound.py`) prices each road at the
  best forecast it can meet in a widened time window, so it is a lower bound
  too. Both are unchanged by the new formula. `R_ref = T_ref` is a constant
  per trip, so it scales the objective without changing the order of routes.
- **Speeds.** Under `open_meteo`, `VisibilitySpeedModel` slows traffic in low
  visibility, so fog also adds real time. Under `station_model` (deployed)
  speeds are free-flow: fog costs only through the fog-risk term.

Older formulas (`combined`, `visibility`) are still available through
`FOGROUTE_FOG_INDEX` / `FOGROUTE_STATION_FOG_INDEX`; with them `R_ref` falls
back to the fastest route's exposure as before.

### What each route shows

The API adds to every route `cost_breakdown` (time_s, fog_s, total_s,
fog_weight), `fog_summary` (minimum visibility, worst band, time under 1 km,
time under 200 m, first low-visibility point) and per segment
`visibility_band`, `fog_risk_rate`, `fog_probability`, `data_valid_time`.
The app shows them as the "How the routes are scored" table, a sentence per
route saying why it lost and at what weight it would win, the sensitivity
row, a visibility-against-distance chart with the next low-visibility stretch,
and a popup on any segment of the selected route.

## 4. Demo scenarios (simulated fog, real router)

`GET /api/v1/demo/scenarios` lists them; a route request with
`exposure: {model: "demo_scenario", scenario, scenario_visibility_m, scenario_snapshot}`
runs the real engine on the real road graph with fog the server simulates
(`pathfinding/scenarios.py`). Every answer is `synthetic_exposure: true`, carries a
`scenario` block and a SYNTHETIC warning, and the app labels it "Simulated fog,
not a forecast" everywhere. The simulation is refused for any other trip (origin
and destination must be within 3 km of the scenario's), so it can never stand in
for a forecast.

Fog patches sit on NH44 between Shahabad and Ambala (30.3338, 76.8349, radius
7 km), a point on the fastest route 10 km from the nearest alternative, chosen
by measuring the clear-air routes, not by tuning outcomes. Delhi (Connaught
Place) → Chandigarh (Sector 17), departing 06:00, balanced weights:

| Scenario | Fog | Result | Fog cost of fastest | Break-even λ |
| --- | --- | --- | --- | --- |
| Clear baseline | none | Fastest (NH44, 4 h 19 min, 252 km) at every λ | 0 | – |
| A | 80 m on NH44 | **Clear route via Karnal wins** (4 h 37 min); fastest totals 4 h 49 min | 30 min | 0.58 |
| B | 300 m over a 200 km radius | **Fastest wins at every λ**: every road has fog in proportion to its length | – | none |
| C | 60 m on NH44 from 2.5 h after departure | Time-aware: **clear route wins**; fog frozen at departure: **fastest wins** and drives into it | 36 min (time-aware), 0 (frozen) | 0.49 |
| D | 600 m on NH44 | **Fastest wins** (2 min fog cost against a 17 min detour) | 2 min | 7.28 |
| D, λ = 10 | 600 m | Clear route wins | | |
| D, 150 m | 150 m | Clear route wins by 1 min | 18 min | 0.95 |

These are asserted by `backend/tests/test_demo_scenarios.py` (`-m regional`,
needs a built store), together with consistency checks: totals equal time plus
weighted fog, segment exposure sums to the route's, segment colours follow the
segment's visibility, and the fog cost recomputed from visibility matches the
engine's. The frontend's `tests/fog.test.ts` checks that each segment's map
colour is its band's colour and that the chart's exposure matches the route's.

## 5. Limitations

- The severity anchors (0.25 at 500 m, 1 at 200 m, 3 at 50 m) are a policy
  choice following the IMD categories, not a calibrated crash-risk model.
  The breakdown shows the exact weights so they can be challenged.
- The station model says only how likely visibility under 1 km is; it cannot
  distinguish shallow from dense fog, and it answers only near stations within
  30 minutes. Long routes mostly use Open-Meteo visibility, whose grid
  (~0.1°) smooths small dense patches.
- Under `station_model`, fog does not slow the speeds used for time; only the
  fog-risk term changes the choice.
- Simulated scenarios use fixed geometry on the Delhi–Chandigarh corridor and
  are deterministic for the same road store.

## 6. Deployment status (20 December 2026, 11:15 UTC)

Live at https://frontend-ashy-psi-90.vercel.app (Vercel frontend and `/api`
proxy) in front of ECS service `fogroute-backend`, task definition revision 2:
image `fogroute-backend:v3-india-fog` (commit `ef723fa`), `FOGROUTE_STORES=india`,
`station_model` with Open-Meteo fallback, synthetic fog disabled except the
labelled `demo_scenario`. Frontend follow-up `2980238` deployed the same day.

Checks before the switch:

| Check | Result |
| --- | --- |
| Production fetches its own forecasts | yes: a new-area route (Jodhpur → Bikaner) raised its call counter from 766 to 954 with all 523 segments forecast; no quota refusals in 24 h. Its budget (8,000/day, 2,000/h, 550/min) is separate from the test machine's |
| Staged road store | S3 copy downloaded back: SHA-256 `1420d9cd…1633` matches, SQLite `quick_check` ok |
| Image | ECR digest `sha256:0b9b485c…913c` equals the local build; arm64/linux; all 84 backend source files identical to commit `ef723fa` |
| Rollback | old task serves until the new one is healthy (minimum healthy 100%); circuit breaker with automatic rollback turned on; script rolls back to the previous revision if the service does not stabilise; revision 1 (`v2-s3data`, `india-northern`) kept |
| Resources | 2 GB task: peak 1.26 GB on a 2,090 km search; 17.7 GB disk free with the 1.27 GB store; no new AWS resources |

Rollout: about 2.5 minutes, no downtime. The new task downloaded the store from
S3 in about 4 s and was ready 6 s after starting.

Tested on the public site after deploying:

- Delhi–Agra 211 km 2 h 42 min, Agra–Jaipur 268 km 3 h 58 min, Delhi–Chandigarh
  265 km 4 h 15 min, Delhi–Jaipur 263 km 4 h 30 min: all real forecasts, a
  recommended route each, 3–5 s. Delhi–Kathmandu is refused as outside India.
- All four demo scenarios, the frozen-at-departure comparison and the 150 m
  variant give the same decisions and break-even weights as locally (0.58, none,
  0.49, 7.28, 0.95); the segment popup, legend, cost table and visibility profile
  work; no console errors or failed requests.

Known behaviour: just after a restart the forecast store is empty, so a burst
of searches over new areas can exceed the 550-calls-a-minute pacing. Those
segments are then shown as "no forecast" and no route is recommended, for up to
a minute, rather than being guessed (seen once for Delhi–Lucknow, fine a minute
later). The call counter restarts with each new task; Open-Meteo counts calls
per address, and each task has its own.
