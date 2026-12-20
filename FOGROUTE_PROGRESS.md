# FogRoute progress

Fog-aware driving routes for India: a time-dependent A* router over
OpenStreetMap roads that prices fog at the moment the vehicle reaches each
road, with a React/MapLibre app.

**Status (20 December 2026): live across all of India** at
https://frontend-ashy-psi-90.vercel.app (branch `phase-3-aws-deploy`, commit `2980238`).

## Live deployment

| Part | Where | Version |
| --- | --- | --- |
| Frontend and `/api` proxy | Vercel project `goat-d91d/frontend`, region bom1 | commit `2980238` |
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
