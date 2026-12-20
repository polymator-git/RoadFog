# FogRoute progress

Fog-aware driving routes for India: a time-dependent A* router over
OpenStreetMap roads that prices fog at the moment the vehicle reaches each
road, with a React/MapLibre app.

**Status (20 December 2026): live across all of India** at
https://phase-3-aws-deploy.d3w0iakvp62v8t.amplifyapp.com (AWS Amplify, primary).
The Vercel copy at https://frontend-ashy-psi-90.vercel.app stays up unchanged as
the rollback until its removal is approved. Branch `phase-3-aws-deploy`.

## Live deployment

| Part | Where | Version |
| --- | --- | --- |
| Frontend | AWS Amplify app `fogroute` (`d3w0iakvp62v8t`), deployed by upload with `deploy/aws/amplify-deploy.sh` | built from the working tree of 20 Dec 2026 (commit `3ddd2b2` + `VITE_API_BASE` switch) |
| API proxy | Lambda `fogroute-api-proxy` behind a function URL: adds the origin secret and forwards `/api/*` to the ALB | `deploy/aws/api-proxy/index.mjs` |
| Rollback frontend | Vercel project `goat-d91d/frontend` with its own `/api` proxy, unchanged | commit `2980238` |
| Backend | AWS ECS Fargate `fogroute/fogroute-backend`, ap-south-1, 1 vCPU / 2 GB ARM, behind ALB `fogroute-alb` (accepts only the proxy's origin header) | task definition revision 2, image `v3-india-fog` (commit `ef723fa`) |
| Road network | all-India Geofabrik store, 1.27 GB, OSM data of 19 Dec 2026, downloaded from S3 at start | `stores/india.v2.sqlite` |
| Fog model | `station_model` (XGBoost on METAR stations, 30-minute horizon) with Open-Meteo forecasts everywhere else | 8,000 Open-Meteo calls a day budgeted |

Every AWS and Vercel resource, its cost and how to remove it:
[deploy/aws/RESOURCES.md](deploy/aws/RESOURCES.md). Estimated running cost is
about $1.75 a day (Fargate, ALB, public IPv4). Rollback:
`aws ecs update-service --cluster fogroute --service fogroute-backend --task-definition fogroute-backend:1 --region ap-south-1`
(returns to the northern-zone store and the previous image).

## Milestones

| Date | Commit | What |
| --- | --- | --- |
| 19 Dec 2026 | `01d2c18` | Route across India; search places nationwide |
| 19 Dec 2026 | `dc44505` | Share stored forecasts; keep to an Open-Meteo call budget |
| 20 Dec 2026 | `5431052` | Phase 2: station-model routing, background prefetch |
| 20 Dec 2026 | `1ed7cb0` | Cached METAR reads and predictions; backend Dockerfile |
| 20 Dec 2026 | `3538eb2` | Phase 3: backend on ECS, frontend on Vercel with a server-side proxy (no CloudFront) |
| 20 Dec 2026 | `ef723fa` | All-India road coverage; "outside India" vs "outside road coverage"; visibility bands and new cost function; cost breakdown, fog profile and segment popup; demo scenarios A–D |
| 20 Dec 2026 | `2980238` | Fog risk in minutes in the summary; popup layering; hardened release script |

## Phase 3 follow-up, 20 December 2026

**Coverage.** Agra was refused because the server only had the northern-zone
road map (no Uttar Pradesh or Uttarakhand), and that refusal said "outside
India". The server now carries the whole of India. Errors say `outside_india`
(checked against India's boundary) apart from `outside_coverage`, and the app
words each differently. Verified live: Delhi–Agra, Agra–Jaipur,
Delhi–Chandigarh, Delhi–Jaipur and Delhi–Lucknow route with real forecasts;
Delhi–Kathmandu is refused as outside India.

**Fog.** The map showed light fog everywhere because the fog score had a
clear-air floor and the display threshold was 5%. Routes are now coloured by
predicted visibility on the IMD fog scale (green, yellow, orange, red, dark
red). Fog is priced as fog-risk time on the travel-time scale, so clear air costs
nothing and each route shows exactly what its fog costs. Details, thresholds,
old and new cost functions and limitations: [docs/fog-routing.md](docs/fog-routing.md).

**Demo mode.** Four simulated, clearly labelled scenarios on the real router
(Delhi → Chandigarh): dense fog makes a longer clear road win (A); uniform fog
keeps the fastest (B); fog forecast at arrival time beats a departure snapshot
(C); marginal fog stays a trade-off with a predictable tipping point (D).

**Tests.** Backend 787 passed (plus 12 regional on the India store); frontend
212 passed; type-check, lint and build clean. Public site checked with headless
Chrome: all scenarios, popup, legend, cost table and profile, no errors.

## Known limitations and next steps

- Fog-risk severity weights follow the IMD categories but are not calibrated
  against crash data.
- The station model gives only P(visibility < 1 km) near stations; long routes
  rely mostly on Open-Meteo's ~0.1° grid.
- Fog does not slow travel times under `station_model`; it only weighs the choice.
- After a restart, a burst of searches over new areas can briefly exceed the
  per-minute forecast pacing; those segments then show "no forecast" for up to a minute.
- The Photon place search refuses requests from the vercel.app domain (403);
  built-in places and map picking work.
- 2 GB of task memory covers one long national search (1.26 GB peak); heavy
  concurrent long searches may need 4 GB (about +$4.5 a month).

## Frontend moved to AWS Amplify, 20 December 2026

```
Before:  Browser ─► Vercel (static site + /api proxy function) ─► ALB ─► ECS Fargate (FastAPI)
Now:     Browser ─► Amplify (static site, HTTPS)
         Browser ─► Lambda function URL (HTTPS, CORS: Amplify only)
                    adds X-Origin-Verify ─► ALB (port 80, header check) ─► ECS Fargate (FastAPI)
Rollback: the Vercel path above, still running.
```

Why a Lambda proxy: Amplify's rewrites cannot add request headers (and only proxy to
HTTPS, while the ALB is HTTP), and API Gateway stops requests at 30 s while long
searches take up to about 130 s. A Lambda function URL allows 150 s, costs nothing at
this traffic, and holds the secret server-side like the Vercel function did. The
browser calls it directly; its address is public and set at build time as
`VITE_API_BASE` (without it the app keeps using same-origin `/api`, so Vercel and
local development are unchanged). The ALB, ECS service, task definition, S3 store and
image were not touched.

**Deploy:** `sh deploy/aws/amplify-deploy.sh`. **Environment:** Amplify app variables
`VITE_API_BASE` (proxy address, public) and `AMPLIFY_MONOREPO_APP_ROOT=frontend`;
Lambda variables `FOGROUTE_ORIGIN_URL` and `FOGROUTE_ORIGIN_SECRET` (from
`~/.fogroute-deploy/origin-secret`). `amplify.yml` holds the build for when the
app is connected to GitHub; that connection needs a one-time GitHub authorisation in
the Amplify console and is not done yet, so automatic deploys on push are not on.
**Rollback:** send users to the Vercel address. Resources, costs and cleanup:
[deploy/aws/RESOURCES.md](deploy/aws/RESOURCES.md).

Tested on the Amplify address:

- HTTPS with HTTP redirected; direct links and refreshes of deep paths load the app;
  security headers as on Vercel, plus HSTS; built files cached for a year.
- The origin secret is in neither the JavaScript nor any API response; the proxy
  refuses non-`/api` paths and `..`, and gives other websites no CORS permission.
- Delhi–Agra 212 km, Agra–Jaipur 268 km, Delhi–Chandigarh 267 km, Delhi–Jaipur
  260 km: identical routes, times and recommendations through Amplify and Vercel.
- Headless Chrome, phone size (412 px) and desktop: search, route, fog colours,
  segment popup, legend, cost table, visibility profile and all four demo scenarios
  (break-even weights 0.58, none, 0.49, 7.28, 0.95 as on Vercel); no console errors
  and no failed API requests.
- Not verified: Photon place search, because this machine's network refuses
  photon.komoot.io; the built-in towns and map picking work. Automatic deploys from
  GitHub (not connected yet).

**Incident during testing.** A Delhi–Bengaluru search (2,100 km, three alternatives)
sent straight to the proxy ran the 2 GB backend task out of memory (exit 137). ECS
replaced it on revision 2 and service was back about 3 minutes later; both frontends
returned 502/503 meanwhile. This weakness predates the migration: any client can ask
for a search that large.

**Trip size limit (written and tested locally, not deployed; awaiting review).**
Cause, found by reproducing it under the same 2 GB limit: the fixed `balanced`
fog-aware search on very long routes in fog (memory grows with labels pushed ×
route length), on top of up to about 1.1 GB that earlier requests leave behind.
The number of alternatives barely matters (+55 MB for three). Changes: trips over
1,000 km in a straight line are refused before any work (422, shown by both
frontends as "too long to plan"); a 500,000-label push ceiling per search; trips
over 500 km plan alone; caches capped by size (graphs 300,000 edges, forecasts
10,000 cell-days); freed memory returned after each plan; corridor cap 700,000
segments. Backend tests: 797 passed, 28 skipped (one existing macOS-only failure).
Details and measurements: [docs/fog-routing.md](docs/fog-routing.md), section 6.

## GPS navigation and visibility-dependent speeds, 20 December 2026 (local, not deployed; awaiting review)

- **Speeds in fog, inside the search.** Every fog model now caps a road's speed at
  the speed that can stop within the forecast visibility (stopping sight distance,
  IRC design values t = 2.5 s, f = 0.35; a design assumption, not measured
  driving). Moderate fog and better slow nothing; dense fog slows fast roads
  first. Fog risk is counted on free-flow seconds (approach B) so slowing is not
  charged twice; `FOGROUTE_FOG_RISK_BASIS=time` gives approach A. Heuristics stay
  admissible (checked against exhaustive search for both models and bases).
  Routes report `fog_delay_s`; demo break-even weights A 0.58 → 0.57, C 0.49 →
  0.40; others unchanged. A demo plan: 4.2 s → 4.6 s.
- **Live GPS navigation.** The web app follows the chosen route with
  `watchPosition`, works out progress on the device, and reports positions
  sparingly (10 s / 100 m on the road, 3 s when off it). The server confirms
  leaving the road (3 fixes over 10 s, threshold max(50 m, 2.5 × accuracy),
  fixes worse than 100 m ignored) before replanning from the current position.
  The simulated drive is a separate, labelled mode. No voice or turn-by-turn.
- Tests: backend 932 passed, 31 skipped (the existing macOS-only memory failure);
  12 regional tests pass on the India store; frontend 231 passed, typecheck, lint and build clean.
  Details: [docs/fog-routing.md](docs/fog-routing.md) "Speeds",
  [docs/PATHFINDING_INTEGRATION.md](docs/PATHFINDING_INTEGRATION.md) "Navigation sessions".
