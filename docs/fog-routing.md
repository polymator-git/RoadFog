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
- **Speeds (visibility-dependent, inside the search).** Every fog model
  (`open_meteo`, `station_model`, `demo_scenario`) slows driving where the
  forecast visibility is too short to stop in (`pathfinding/speed.py`,
  `SightDistanceSpeedModel`). The speed on a road is
  `min(free-flow speed, v_cap(visibility))`, where `v_cap` is the speed whose
  stopping sight distance equals the visibility:
  `d = v·t + v²/(2·f·g)` with perception-reaction time `t = 2.5 s` and
  longitudinal friction `f = 0.35`, the design values of IRC:73 / IRC:66,
  solved for `v` (floor 10 km/h). That gives 21 km/h at 20 m, 43 km/h at
  50 m, 68 km/h at 100 m, 89 km/h at 150 m and 106 km/h at 200 m, so moderate
  fog and better slow nothing on Indian roads; dense fog slows the faster roads
  first, and a 20 km/h street only below about 19 m. **These are design
  assumptions, not measured driving behaviour**: drivers are known to drive
  faster than their sight distance allows in fog, and night-time headlight
  range is not modelled. The parameters can be changed with
  `FOGROUTE_FOG_REACTION_S`, `FOGROUTE_FOG_FRICTION`, `FOGROUTE_FOG_MIN_KPH`;
  `FOGROUTE_VISIBILITY_SPEEDS=table` restores the older step table
  (`VisibilitySpeedModel`, uncalibrated factors) and `off` free-flow speeds.
  Travel time is integrated slot by slot through the forecast
  (`travel_time.VisibilityTravelTime`), so a road entered before the fog forms
  is fast at its start and slow after; each label's arrival time carries the
  slowdown to the next road (FIFO holds: it is checked against a small-step
  simulation). The search, not a later replay, sees these times.
- **Counting fog once.** Slower driving in fog is already a cost in the time
  term. If the fog risk were also counted per second driven, the same slowdown
  would be charged twice (approach A). By default fog risk is therefore
  counted per second *at free-flow speed*, i.e. per metre of road
  (approach B, `FOGROUTE_FOG_RISK_BASIS=distance`; `time` selects A):
  `R = Σ severity × free-flow seconds`. Slowing in fog then adds time only.
  On the demo scenarios A raises the fastest route's fog risk by 23 % in
  scenario C (2,137 → 2,638 fog-risk s) for the same road and visibility, and
  lowers the break-even weight from 0.40 (B) to 0.33; B leaves the fog risk
  where it was without speeds (2,137) and moves the break-even weight only
  through the real extra time (0.49 → 0.40). B is the default for that reason.
- **Admissibility with speeds.** Free-flow time stays a lower bound on every
  road (the cap only lowers speeds), so the reverse-Dijkstra heuristic is
  unchanged. The forecast bound takes, for each chain of roads and time
  window, the best (highest) cap any of its cells allows and uses
  `max(free-flow time, length / best cap)`, which is a lower bound because
  `Σ lᵢ / min(vᵢ, c) ≥ max(Σ lᵢ / vᵢ, Σ lᵢ / c)`; under the distance basis its
  fog bound is the least rate times free-flow seconds. Chain hops span only
  roads of one free-flow speed, so one slowness factor applies to all of them.
  Both are checked against an exhaustive search on random networks for both
  speed models and both bases (`tests/test_fog_integration.py`).
- **Cost.** A road that nothing in the loaded forecast can slow is timed at free
  flow without the slot-by-slot sum (checked equal by
  `tests/test_visibility_speeds.py`). A demo plan that took 4.2 s at free flow
  takes 4.6 s with speeds; scenarios with dense fog on fast roads take
  5.5–7 s.
- **What a route reports.** `fog_delay_s` per route (drive time minus the same
  route at free flow) and `free_flow_s` per segment; `provenance.speed_model`
  names the model and its parameters.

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
| A | 80 m on NH44 | **Clear route via Karnal wins** (4 h 37 min); fastest totals 4 h 49 min (14 s of it fog slowing) | 30 min | 0.57 |
| B | 300 m over a 200 km radius | **Fastest wins at every λ**: every road has fog in proportion to its length | – | none |
| C | 60 m on NH44 from 2.5 h after departure | Time-aware: **clear route wins**; fog frozen at departure: **fastest wins** and drives into it; fog slows the fastest by 3 min 10 s | 36 min (time-aware), 0 (frozen) | 0.40 |
| D | 600 m on NH44 | **Fastest wins** (2 min fog cost against a 17 min detour) | 2 min | 7.28 |
| D, λ = 10 | 600 m | Clear route wins | | |
| D, 150 m | 150 m | Clear route wins by 1 min | 18 min | 0.95 |

With visibility-dependent speeds only A (80 m, a cap of 59 km/h) and C (60 m,
48 km/h) slow NH44; the caps of B (300 m, 135 km/h) and D (600 m; 150 m:
89 km/h) are above its free-flow speed, so those results are unchanged. Without speeds
(`FOGROUTE_VISIBILITY_SPEEDS=off`) the break-even weights were 0.58 and 0.49.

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
- Visibility-dependent speeds rest on stopping-sight-distance design values
  (IRC:73 / IRC:66), not on observed speeds in Indian fog. Real drivers often
  go faster than this, and slower on poor roads; night-time headlight range,
  wet surfaces and heavy vehicles' longer braking are not modelled. A station
  model answer (a probability, no visibility) slows nothing.
- Simulated scenarios use fixed geometry on the Delhi–Chandigarh corridor and
  are deterministic for the same road store.

## 6. Trip size limit (memory on the 2 GB task)

**Why.** On 20 December 2026 a Delhi–Bengaluru request (1,740 km in a straight
line, three alternatives) ran the backend task out of memory (exit 137), and both
frontends were down for about 3 minutes. Reproduced locally with the production
image under the same 2 GB limit (Docker, no swap, 1 CPU, live forecasts):

| Trip | Straight line | Peak memory, fresh task |
| --- | --- | --- |
| Delhi–Chandigarh / Delhi–Agra | 239 / 178 km | 0.50 / 0.47 GB |
| Delhi–Lucknow / Delhi–Varanasi / Delhi–Patna | 417 / 679 / 853 km | 0.73 / 0.86 / 0.75 GB |
| Mumbai–Bengaluru / Delhi–Ahmedabad / Amritsar–Gorakhpur | 845 / 776 / 987 km | 0.74 / 0.70 / 0.65 GB |
| Delhi–Mumbai / Delhi–Kolkata / Mumbai–Kolkata | 1,148 / 1,304 / 1,655 km | 0.81 / 0.83 / 0.87 GB |
| Delhi–Bengaluru, 0 / 3 alternatives | 1,740 km | 1.31 / 1.36 GB |
| Guwahati–Delhi, 0 or 2 alternatives | 1,459 km | out of memory (also at 3.5 GB) |
| Kanyakumari–Srinagar | 2,904 km | out of memory (also at 3.5 GB) |

What uses the memory, measured stage by stage:

- **Not the alternatives.** Three extra alternatives added 55 MB to Delhi–Bengaluru;
  Guwahati–Delhi ran out with none. The runaway search is the fixed `balanced`
  role (time and fog weighted equally), which runs whatever `alternatives` is.
- **Long routes in fog.** In that search each pushed label stays in the heap until
  popped, and every 32nd one copies its route's nodes for loop checks, so memory
  grows with pushes × route length. On Guwahati–Delhi with tonight's fog it pushed
  about 110,000 labels a second at about 1.3 KB each (labels stayed near 9,000:
  the old label cap never acted). Without fog the same trip stays at 0.7 GB.
- **The road graph**: about 0.8 KB per edge; 700,000 edges for Delhi–Bengaluru.
- **What stays between requests**: up to 3 cached graphs of any size, the
  forecast cache (up to 20,000 cell-days, about 0.25 GB), the station model's
  data (about 0.4 GB, fixed), and about 0.4 GB of freed memory glibc kept. After
  the production-like sequence of the day it was 1.08 GB before the long trip
  started, which is why production failed where a fresh task did not.

**The limits** (all set by environment variables; defaults chosen for 2 GB):

| Limit | Default | Variable | Effect |
| --- | --- | --- | --- |
| Longest trip | 1,000 km straight line | `FOGROUTE_MAX_TRIP_KM` | Refused in about 30 ms with 422 `graph_too_large`, `reason: trip_too_long`, `distance_km`, `limit_km` and a message, before any road or forecast is loaded (also for `/routing/prewarm` and navigation). Every measured trip under it peaked below 0.9 GB fresh; the first failures were at 1,459 km. Clients already show this code as "That trip is too long to plan — split it into shorter legs". |
| Push ceiling per search | 500,000 | `FOGROUTE_MAX_SEARCH_PUSHES` | Truncates a runaway search like the label cap: best route so far, flagged approximate. Normal searches pushed at most 385,000 (Delhi–Varanasi, shortest role). With synthetic fog along Guwahati–Delhi (limit raised to 2,000 km for the test) the plan finished at 0.98 GB with it, and ran out of memory without it. |
| Long trips plan alone | over 500 km | `FOGROUTE_LONG_TRIP_KM` | Such a plan takes every plan slot; shorter ones still run two at a time. A burst of 10 simultaneous searches ran out of memory without this; with it the peak was 1.45–1.53 GB, and 3–4 of the 10 waited past the 40 s request limit (clean 504). |
| Corridor size | 700,000 candidate segments | `FOGROUTE_MAX_SEGMENTS` | Counted from the store's index before reading; a wider retry over it stops widening. Trips under 1,000 km need at most about 460,000 at the first corridor. |
| Graph cache | 3 graphs and 300,000 edges | `FOGROUTE_GRAPH_CACHE`, `FOGROUTE_GRAPH_CACHE_EDGES` | About 0.25 GB between requests; the graph just loaded is always kept. |
| Forecast cache | 10,000 cell-days | `FOGROUTE_FORECAST_CACHE_CELL_DAYS` | About 0.12 GB; some 15 long trips. |
| Freed memory | returned after each plan | — | `malloc_trim` (Linux) gave back about 0.4 GB after a sequence of long plans. |

After the change the day's sequence of 11 trips held at most 0.83 GB between
requests (was 1.28 GB) and peaked at 1.14 GB (was 1.39 GB); the four main routes
are identical to production. A bigger task (4 GB, about +$4.5 a month) would
allow longer trips; then raise the limits above together.

## 7. Deployment status (20 December 2026, 11:15 UTC)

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
