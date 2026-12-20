# FogRoute

**Fog-aware driving routes for India.** FogRoute plans a drive on real Indian
roads and compares routes by travel time *and* by the fog each one is forecast
to drive through, at the time the car actually reaches each stretch of road.

**Live app:** https://phase-3-aws-deploy.d3w0iakvp62v8t.amplifyapp.com
(phones and desktops; covers all of India)

![FogRoute comparing three routes from Delhi to Agra on the live forecast](docs/images/route-comparison.png)

> **Fog here is a forecast, not an observation.** The fog-risk score is an
> uncalibrated comparison score. It is not a probability of fog or of a crash,
> and FogRoute never describes a route as safe. Wherever the app shows made-up
> fog (the demo scenarios), it is labelled "Simulated fog, not a forecast".

---

## Contents

1. [The problem](#1-the-problem)
2. [The solution and key features](#2-the-solution-and-key-features)
3. [Architecture](#3-architecture)
4. [Fog prediction and route optimisation](#4-fog-prediction-and-route-optimisation)
5. [Data sources and pipeline](#5-data-sources-and-pipeline)
6. [Technology stack](#6-technology-stack)
7. [Screenshots](#7-screenshots)
8. [Running it locally](#8-running-it-locally)
9. [AWS deployment](#9-aws-deployment)
10. [Testing and performance](#10-testing-and-performance)
11. [Limitations and future work](#11-limitations-and-future-work)
12. [Team and acknowledgements](#12-team-and-acknowledgements)

**What is live, and what is not.** Every section uses these labels:

| Label | Meaning |
| --- | --- |
| ✅ **Deployed** | Running in the public app today |
| 🧪 **Built, not deployed** | Written and tested locally, waiting for review |
| 🗺️ **Planned** | Not built yet |

---

## 1. The problem

Every winter, dense fog covers the Indo-Gangetic plain, from Punjab through
Delhi to Bihar. Visibility on national highways drops below 50 m, often within
an hour and often only along certain stretches. Fog is one of the leading
weather causes of road crashes in North India, and it causes pile-ups on
expressways almost every season.

Navigation apps route by traffic and distance. They do not know that the
fastest road runs through a band of dense fog between 05:00 and 08:00, while a
road 10 km away is clear. Drivers learn this only when they are already in the
fog.

Fog makes three things hard:

- **It moves and changes.** Conditions at departure say little about the
  conditions three hours later, 200 km down the road.
- **It is patchy.** A route is only as safe as its worst stretch, so averages
  over a whole route hide what matters.
- **It is a trade-off.** A detour costs real time, so a driver needs to see
  what avoiding fog costs and what it buys, not just be handed a route.

## 2. The solution and key features

FogRoute runs a time-dependent route search on India's road network
(OpenStreetMap). Each road segment is scored with the fog forecast for the
moment the vehicle reaches it, and the search minimises:

```
cost = travel time + λ × fog-risk time
```

λ is the user's chosen priority, from *Fastest* (×0) to *Least fog* (×5). The
app then explains the choice: what the fog costs, what the detour costs, and at
what λ a different route would win.

### Features

| Feature | Status |
| --- | --- |
| Routing anywhere in India: one 1.27 GB road store built from the full OSM India extract | ✅ Deployed |
| Up to three routes on different roads, each with time, distance and fog | ✅ Deployed |
| Time-dependent fog: each segment priced at its forecast arrival time | ✅ Deployed |
| Roads coloured by forecast visibility on the IMD fog scale, with a legend | ✅ Deployed |
| "How the routes are scored" table: time, fog risk, minutes under 1 km and under 200 m, worst visibility, total cost | ✅ Deployed |
| Break-even fog weight ("would win only if fog counted less than ×0.58") and a sensitivity row for λ from 0 to 10 | ✅ Deployed |
| Visibility-along-the-route chart, and a popup on any segment (visibility, intensity, forecast time, arrival time, road, source) | ✅ Deployed |
| Departure-time comparison over a window ("Leave 18:45") | ✅ Deployed |
| Forecast playback along the route, and a fog layer over the map | ✅ Deployed |
| Four demo scenarios with simulated fog on the real router, each clearly labelled | ✅ Deployed |
| Clear errors for "outside India", "outside coverage" and "no route" | ✅ Deployed |
| Place search (Photon/OSM), plus 94 built-in towns as a fallback | ✅ Deployed (see [limitations](#11-limitations-and-future-work)) |
| Turn-by-turn navigation with **simulated** position playback, labelled as simulated | ✅ Deployed |
| Station-level XGBoost fog model, with Open-Meteo for everything else | ✅ Deployed, but in practice answers from Open-Meteo only; see [§4.1](#41-where-the-fog-forecast-comes-from) |
| Trip-size limit: trips over 1,000 km refused before any work, and memory caps against out-of-memory crashes | 🧪 Built, not deployed |
| Live GPS tracking during navigation | 🗺️ Planned |
| Better small-town search ranking | 🗺️ Planned |
| Live METAR feed for the station model | 🗺️ Planned |

## 3. Architecture

### 3.1 Infrastructure

Everything runs in AWS `ap-south-1` (Mumbai).

```mermaid
flowchart LR
    user(["Browser<br/>phone or desktop"])

    subgraph amp["AWS Amplify Hosting"]
        spa["React + MapLibre SPA<br/>static build, HTTPS, HSTS"]
    end

    subgraph lam["AWS Lambda"]
        proxy["fogroute-api-proxy<br/>Function URL, Node 22<br/>CORS: the app's origins only"]
    end

    subgraph vpc["VPC"]
        alb["Application Load Balancer<br/>forwards only requests that carry<br/>the origin header; refuses the rest"]
        subgraph ecs["ECS Fargate · 1 vCPU / 2 GB ARM"]
            api["FastAPI backend<br/>routing engine + fog models"]
            disk[("India road store<br/>SQLite, 1.27 GB")]
        end
    end

    s3[("S3<br/>road store, station data")]
    ecr[("ECR<br/>backend image")]
    om["Open-Meteo<br/>forecast API"]
    tiles["OpenFreeMap<br/>vector tiles"]
    photon["Photon<br/>place search"]

    user -- "page + assets" --> spa
    user -- "/api/*" --> proxy
    proxy -- "adds secret origin header<br/>(server side only)" --> alb
    alb --> api
    api --- disk
    s3 -. "copied at start-up" .-> disk
    ecr -. "image" .-> api
    api -- "hourly forecasts,<br/>budgeted calls" --> om
    user -- "map tiles" --> tiles
    user -- "geocoding" --> photon
```

- **Why a proxy.** The load balancer only serves requests that carry a secret
  origin header. The secret is held by the Lambda proxy as a server-side
  environment variable. It is never in the JavaScript bundle; the deploy
  script refuses to upload a build that contains it. The proxy forwards only
  `/api/...` paths, caps request bodies at 1 MB, passes on a short allow-list of
  headers, and answers CORS only for the app's own origins.
- **Vercel rollback.** An earlier deployment on Vercel (with an equivalent
  serverless proxy) is still running as a rollback. Both front ends call the
  same backend.

### 3.2 A route request

```mermaid
sequenceDiagram
    autonumber
    participant B as Browser
    participant P as Lambda proxy
    participant A as ALB
    participant E as Routing engine (ECS)
    participant S as Road store (SQLite)
    participant F as Forecast store / Open-Meteo

    B->>P: POST /api/v1/routing/prewarm (once both ends are picked)
    P->>A: + origin header
    A->>E: forward
    E->>S: load the corridor's roads into the graph cache
    B->>P: POST /api/v1/optimize-route
    P->>A: + origin header
    A->>E: forward
    E->>E: check coverage (in India? in the store?)
    E->>S: corridor graph (from the cache if prewarmed)
    E->>F: forecast for the whole corridor before any search<br/>(stored and shared, only missing cells are downloaded)
    E->>E: time-dependent A*: fastest route
    E->>E: compare departure times in the window
    E->>E: cost-optimal route and alternatives<br/>at the chosen departure
    E->>E: cost breakdown, fog summary,<br/>per-segment visibility bands
    E-->>A: routes + explanation + provenance (JSON)
    A-->>P: response
    P-->>B: response
    B->>B: draw routes coloured by visibility,<br/>score table, profile chart
```

The web app sends a three-hour departure window, a 45-minute detour limit
and a request for three routes. The answer includes `timings` for each stage:
graph loading, the first route, departures, alternatives and the total.

### 3.3 Inside the backend

```mermaid
flowchart TB
    req["optimize-route request"] --> cov{"Coverage<br/>check"}
    cov -- "outside India / store" --> err["422 with a reason"]
    cov --> corr["Corridor<br/>15% of crow distance;<br/>road class by trip length"]
    corr --> roads["RegionalGraphProvider<br/>SQLite block store → graph"]
    corr --> fc["Exposure model<br/>station_model → Open-Meteo fallback<br/>or demo_scenario (synthetic)"]
    roads --> astar["Time-dependent A*: fastest route<br/>labels carry exact arrival times"]
    fc --> astar
    astar --> dep["Departure-time comparison<br/>over the window"]
    dep --> alt["Cost-optimal route and alternatives<br/>on different roads, at the chosen departure"]
    alt --> out["Cost breakdown · break-even λ ·<br/>sensitivity · fog summary · segments"]
```

## 4. Fog prediction and route optimisation

### 4.1 Where the fog forecast comes from

The routing engine never imports a fog model directly. Each model is wrapped
as a provider that answers "how foggy will (lat, lon) be at time t?". The
engine decides where and when to ask, batches the questions, and caches the
answers ([`docs/fog-prediction-interface.md`](docs/fog-prediction-interface.md)).

| Model | What it is | Used for |
| --- | --- | --- |
| `station_model` (production default) | XGBoost classifier from 12 half-hour METAR observations at an airport station. Predicts P(visibility < 1 km) **30 minutes ahead**. Answers only near a station and within that horizon; every other question goes to `open_meteo`. The two are never blended. | ✅ Deployed |
| `open_meteo` | Open-Meteo hourly forecast visibility on a 0.1° grid, for today up to 7 days ahead | ✅ Deployed (fallback) |
| `demo_scenario` | Simulated fog patches on the Delhi–Chandigarh corridor. Synthetic and labelled; refused for any other trip | ✅ Deployed (demo only) |

**What production actually uses.** The station model needs observations from
the last 30 minutes. The deployed observations file ends on 17 December 2026,
and no live METAR feed is connected yet. So every station question falls
through, and **all live fog on the map comes from Open-Meteo**. The map legend
shows this ("Open-Meteo, loaded 18:08"). Missing or failed forecasts are
reported as *unknown*, never as clear, and a route with unknown fog is not
recommended on fog.

**The station model, in numbers.** Trained by `backend/train_xgboost_30m.py`:

- **Stations:** six North Indian airports (VIDP Delhi, VIAR Amritsar, VILK
  Lucknow, VEPT Patna, VEBN Varanasi, VEGY Gaya).
- **Data:** IEM ASOS/METAR observations.
- **Split:** chronological. Training before 2022, validation 2022–2023, test
  from 2024 (192,845 test sequences).
- **Target:** visibility below 1 km, 30 minutes ahead. This is a proxy for
  fog, not confirmed meteorological fog.

| Test metric | XGBoost (calibrated, threshold 0.43) | Persistence ("stays as it is now") |
| --- | --- | --- |
| Precision | 0.946 | 0.933 |
| Recall | 0.929 | 0.931 |
| F1 | **0.937** | 0.932 |
| Brier score | 0.0070 | – |

The decision threshold and isotonic calibration were fitted on validation data
only. The model only narrowly beats persistence. Its companion *visibility
regressor* does **not** beat persistence (MAE 154.6 m against 113.8 m) and is
not used for routing. Both results are recorded in
`backend/models/trained/xgboost_30m_training_metadata.json`.

### 4.2 Visibility scale

One scale is used throughout: in the API, on the map and in the charts. It is
defined in `backend/pathfinding/visibility.py` and mirrored in
`frontend/src/lib/visibility.ts`.

| Band | Visibility | Basis |
| --- | --- | --- |
| Good visibility | ≥ 1 km | WMO definition of fog |
| Shallow fog | 500–999 m | IMD category |
| Moderate fog | 200–499 m | IMD category |
| Dense fog | 50–199 m | IMD category |
| Very dense fog | < 50 m | IMD category |

The fog bands also get darker and wider on the map, so they never depend on
colour alone.

### 4.3 The cost function

```
cost = time + λ · fog-risk time
fog-risk time = Σ severity(visibility when the segment is driven) × seconds on it
```

`severity` is linear in log(visibility) between these anchors, and capped:

| Visibility | ≥ 1000 m | 500 m | 200 m | ≤ 50 m |
| --- | --- | --- | --- | --- |
| Severity (risk-seconds per second) | 0 | 0.25 | 1 | 3 |

So at λ = 1, a minute in 200 m fog costs the same as one extra minute of
driving, and a minute in 50 m fog costs three. Clear air costs nothing. That
is why the fastest route wins when there is no fog, and fog changes the answer
only where there is fog.

The user picks λ as a priority: **Fastest ×0, Mostly time ×0.5, Balanced ×1
(default), Mostly less fog ×2, Least fog ×5**. A detour limit (default
45 minutes) caps what any weight can buy.

Because time and fog share one unit (seconds), the choice is linear in λ. This
gives:

- an exact **break-even weight** for each losing route, and
- a **sensitivity row** showing which route wins at λ = 0, 0.25, 0.5, 1, 2, 5
  and 10.

### 4.4 The search

- **Time-dependent A\*.** Each search label carries the exact arrival time, and
  each road is priced with the forecast for that time
  (`backend/pathfinding/search/time_dependent.py`).
- **Admissible heuristics.**
  - A reverse Dijkstra over free-flow time, counting fog as 0. It never
    overestimates, because severity ≥ 0.
  - A forecast-aware bound (`search/forecast_bound.py`) that prices each road
    at the best forecast it can meet in a widened time window.
- **Corridors.** A search reads only the roads in a buffer of 15% of the crow
  distance around the trip. The smallest road class used depends on trip
  length: above 150 km only secondary roads and bigger, above 400 km only
  primary roads and bigger. If no route is found, the buffer widens to 30%, and
  then smaller roads are added.
- **Chains.** Runs of road with no junction are driven in one search step.
- **Alternatives.** Up to three routes on substantially different roads, or a
  stated reason why not.
- **Departure times.** Departures across the window are compared, and none is
  recommended outside the forecast's coverage.
- **Budgets.** A search stops after its time budget and reports that it was
  cut short. A long search ends once its route is proven within 3% of the best.

### 4.5 Demo scenarios

The demos run the real router on real roads, with fog simulated by the server
(`backend/pathfinding/scenarios.py`). The fog patch sits on NH44 between
Shahabad and Ambala (7 km radius). That spot was chosen by measuring the
clear-air routes, not by tuning the outcomes. Trip: Delhi → Chandigarh,
departing 06:00, Balanced weight.

| Scenario | Fog | Result | Break-even λ |
| --- | --- | --- | --- |
| Baseline | none | Fastest route (NH44) at every λ | – |
| **A** | 80 m on NH44 | Clear route via Karnal wins: 17 min longer, avoids 30 min of fog risk | 0.58 |
| **B** | 300 m everywhere | Fastest wins at every λ: fog is in proportion to road length | none |
| **C** | 60 m on NH44, starting 2.5 h after departure | Time-aware: clear route wins. Fog frozen at departure: fastest wins and drives into it | 0.49 |
| **D** | 600 m on NH44 | Fastest wins (2 min fog cost against a 17 min detour); at 150 m the detour wins | 7.28 (600 m), 0.95 (150 m) |

`backend/tests/test_demo_scenarios.py` asserts these outcomes, along with
consistency checks:

- each total equals time plus weighted fog;
- segment exposures add up to the route's;
- each segment's colour matches its visibility.

## 5. Data sources and pipeline

| Source | Used for | Status |
| --- | --- | --- |
| [OpenStreetMap](https://www.openstreetmap.org) via the [Geofabrik India extract](https://download.geofabrik.de/asia/india.html) | Road network | ✅ Deployed |
| [Open-Meteo](https://open-meteo.com) forecast API | Hourly visibility, humidity, dew point, wind, cloud on a 0.1° grid | ✅ Deployed |
| [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu) ASOS/METAR | Station observations: training and station-model input | ✅ Training; static snapshot in production |
| [OpenFreeMap](https://openfreemap.org) | Vector map tiles | ✅ Deployed |
| [Photon](https://photon.komoot.io) (komoot) | Place search | ✅ Deployed |
| IMD AWS/ARG, MOSDAC INSAT-3D/3DR fog products, WiFEX, ERA5 | Ground stations, satellite fog, research and reanalysis | 🗺️ Investigated, not integrated ([`docs/DATA_SOURCE_REFERENCE.md`](docs/DATA_SOURCE_REFERENCE.md)) |

```mermaid
flowchart LR
    subgraph offline["Offline (laptop)"]
        pbf["Geofabrik<br/>india-latest.osm.pbf<br/>1.7 GB"] --> ingest["python -m pathfinding.ingest india<br/>split ways at junctions,<br/>multi-level blocks, validate"]
        ingest --> store[("india.v2.sqlite<br/>1.27 GB")]
        iem["IEM METAR CSVs<br/>2000–2026"] --> build["data_pipeline/<br/>build_training_dataset.py"]
        build --> train["train_xgboost_30m.py<br/>chronological split,<br/>isotonic calibration"]
        train --> model["models/trained/<br/>xgboost_30m_*.json"]
    end
    subgraph aws["AWS"]
        store --> s3[("S3")]
        model --> img["Docker image (ECR)"]
        s3 --> task["ECS task"]
        img --> task
        om["Open-Meteo"] -- "on demand, budgeted;<br/>background refresh of<br/>recently used cells" --> task
    end
```

- **Road store.** `pathfinding.ingest` downloads the extract and splits ways at
  junctions. It writes a multi-level block store: small roads are dropped at
  the coarser levels used for long trips. The store is read back in full and
  validated before it is published. India took 26 minutes on a laptop.
- **Forecasts.** These are downloaded before a search, never during one. Up
  to 100 places go in one HTTP request. Stored forecasts are shared across
  requests and reused until the weather model runs again. The app keeps to
  its own budget below the free service's limits: 550 calls a minute, 2,000
  an hour and 8,000 a day. A stale forecast (up to 12 h old) is shown, but
  nothing is recommended from it.
- **No synthetic data leaks into answers.** Synthetic models are refused
  unless the server explicitly allows them. Every synthetic answer carries
  `synthetic_exposure: true` and a warning.

## 6. Technology stack

| Layer | Technology |
| --- | --- |
| Frontend | React 19, TypeScript 6, Vite 8, MapLibre GL 6 on OpenFreeMap vector tiles, Vitest, ESLint |
| Backend | Python 3.13, FastAPI, Uvicorn (uvloop, httptools), Pydantic 2, NumPy, SciPy, NetworkX, httpx |
| Fog model | XGBoost 3, pandas; scikit-learn for training only (calibration is applied as plain breakpoints); PyTorch LSTM experiments (`train_lstm.py`, not deployed) |
| Road data | OSM PBF → `osmium` → SQLite block store; `osmnx`/`geopandas` for the optional ingest path |
| Hosting | AWS Amplify Hosting, Lambda Function URL (Node 22, arm64), ALB, ECS Fargate (ARM), ECR, S3, CloudWatch Logs |
| Previous hosting | Vercel, with a serverless proxy; kept as a rollback |

## 7. Screenshots

All screenshots below are captured from the live app on Amplify with headless
Chrome on 20 December 2026. The live routes show the real forecast for that
evening, which had no fog on these roads. The fog screenshots come from
demo scenario A and are labelled as simulated in the app.

| Map and demos | Route comparison (live forecast) |
| --- | --- |
| ![Home screen with the map of North India, recent trips and the four fog demo scenarios](docs/images/home.png) | ![Delhi to Agra: three routes with travel times on the map and a route list](docs/images/route-comparison.png) |

**Fog visualisation (demo A, simulated fog).** The fastest road, NH44, turns
red where it crosses the dense fog patch near Ambala. FogRoute recommends the
clear route via Karnal (4 h 33 min) over the fastest one (4 h 15 min).

![Demo scenario A: the fastest route crosses simulated dense fog near Ambala; the recommended route avoids it](docs/images/fog-visualisation-demo.png)

**Segment details.** Tapping a segment of the selected route shows visibility,
fog intensity, the forecast time, when you get there, the road and the data
source.

![Popup on a dense-fog segment of NH44: visibility 80 m, intensity 2.32, road Grand Trunk Road, source simulated scenario](docs/images/segment-popup.png)

| Cost breakdown (demo A) | Phone layout (live forecast) |
| --- | --- |
| ![Table scoring three routes: travel time, fog risk, minutes under 1 km and 200 m, worst visibility, fog cost and total; with break-even explanations and a sensitivity row](docs/images/cost-breakdown.png) | ![Delhi to Jaipur on a phone: routes on the map, legend and the bottom sheet](docs/images/mobile-route.png) |

**Visibility along the route** (live forecast, Delhi → Agra; no fog forecast):

![Visibility profile chart from start to 211 km, staying in the good-visibility band](docs/images/visibility-profile.png)

## 8. Running it locally

### Requirements

- Python 3.13
- Node.js 22.13+ (22 line), 24, or 26+
- A browser with WebGL 2
- About 12 GB of free disk to build a road store. The Northern Zone store is
  0.2 GB and builds in about 3 minutes; all of India needs 4.1 GB of free
  memory to build.

### Backend

```sh
cd backend
python3.13 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
pip install -r requirements-ingest.txt       # to build road stores
pip install -r requirements-station.txt      # optional: station XGBoost model

cp .env.example .env                         # optional; every setting has a default
python -m pathfinding.ingest india-northern  # download + build the Northern Zone store
# or: python -m pathfinding.ingest india     # all of India (1.7 GB download, ~26 min)

uvicorn main:app --port 8000
curl http://127.0.0.1:8000/api/v1/routing/status
```

Stores go to `~/.local/share/fogroute/stores` unless `FOGROUTE_DATA_DIR` is
set. The demo scenarios need the server to allow synthetic fog:
`FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=1`.

### Frontend

```sh
cd frontend
npm ci
npm run dev        # http://localhost:5173, forwards /api to http://127.0.0.1:8000
```

- **Different backend address:** set `FOGROUTE_API_URL` in
  `frontend/.env.local`.
- **Testing on a phone on the same Wi-Fi:** `npm run dev:lan`.
- **Secrets:** never put one in a `VITE_` variable; those end up in the public
  JavaScript.

More detail:

- [`frontend/README.md`](frontend/README.md)
- [`docs/routing-deployment.md`](docs/routing-deployment.md)
- [`docs/routing-api.md`](docs/routing-api.md), the API reference

### Main API endpoints

| Method and path | Purpose |
| --- | --- |
| `POST /api/v1/optimize-route` | Routes, alternatives, departure comparison and cost breakdown |
| `POST /api/v1/routing/prewarm` | Load a corridor's roads ahead of time, and its forecast too if a `departure_time` is sent (the web app sends only the two ends) |
| `GET /api/v1/routing/status` | Stores, models, plan slots, weather-call budget |
| `GET /api/v1/forecast/field` | Gridded visibility forecast for the map's fog layer |
| `GET /api/v1/demo/scenarios` | The simulated-fog demo scenarios |
| `POST /api/v1/navigation/start`, `…/{id}/location` | Navigation sessions (positions are simulated in the app today) |

## 9. AWS deployment

| Component | Service | Configuration | Status |
| --- | --- | --- | --- |
| Web app | Amplify Hosting | Static Vite build; SPA rewrite; security headers (HSTS, nosniff, `X-Frame-Options: DENY`, `Permissions-Policy`); immutable caching on hashed assets | ✅ Primary |
| API proxy | Lambda + Function URL | Node 22 arm64, 256 MB, 150 s timeout; CORS limited to the app's origins | ✅ |
| Load balancer | ALB | Forwards only requests with the origin header; refuses all others; 120 s idle timeout | ✅ |
| Backend | ECS Fargate | 1 vCPU / 2 GB ARM, one task; deployment circuit breaker with rollback; 300 s health-check grace | ✅ |
| Images | ECR | `fogroute-backend` | ✅ |
| Data | S3 | Road stores and station data, copied to the task at start-up (`backend/fetch_data.py`) | ✅ |
| Logs | CloudWatch Logs | 7 days for the backend, 14 days for the proxy | ✅ |
| Rollback front end | Vercel | Same app, equivalent proxy | ✅ Kept until removal is approved |

**Deploying.** The scripts are in `deploy/aws/`:

- `amplify-deploy.sh` builds the front end with the proxy URL, checks that
  the build holds no secret, uploads it and smoke-tests the live site.
- `release-v3.sh` registers a new ECS task-definition revision and rolls the
  service to it.

`deploy/aws/RESOURCES.md` lists every resource, its cost and its clean-up
command.

**Cost.** The backend (Fargate task plus ALB) is about $1.75 a day. Amplify and
Lambda together are under $1 a month at demo traffic. The account runs on AWS
credits.

**Secrets.** The only secret is the ALB origin header value. It lives in the
Lambda's and Vercel's server-side environment and in an untracked local file.
It is not in this repository, the JavaScript bundle or any response.

## 10. Testing and performance

### Tests

| Suite | Command | Result (20 Dec 2026) |
| --- | --- | --- |
| Backend unit and integration (35 files) | `cd backend && python -m pytest` | 797 passed, 28 skipped. 1 failure that also fails on unchanged code: it reads `/proc/meminfo`, which macOS lacks |
| Backend regional (real India store) | `python -m pytest -m regional` | Demo-scenario outcomes and consistency checks |
| Frontend (19 files) | `cd frontend && npm test && npm run typecheck && npm run lint` | 212 passed; type check and lint clean |
| Live app | Headless Chrome against the Amplify URL | Desktop 1400 px and phone 412 px: search, routes, demos, popup, legend, cost table, profile; no console errors |

The backend count includes 10 tests for the trip-size limit, which is
🧪 built but not deployed.

### Route checks on the live app

The same answers came through Amplify and Vercel:

| Trip | Distance | Time |
| --- | --- | --- |
| Delhi – Agra | 212 km | 2 h 44 min |
| Agra – Jaipur | 268 km | 3 h 58 min |
| Delhi – Chandigarh | 267 km | 4 h 15 min |
| Delhi – Jaipur | 260 km | 4 h 26 min |

### Latency

Measured with `python -m benchmarks.fresh_search` on a 12-thread laptop. Each
request is the web app's own: a three-hour departure window, three routes,
Open-Meteo forecast. Times in seconds:

| Trip | New corridor: fastest route | New corridor: full answer | Repeat |
| --- | --- | --- | --- |
| Delhi – Chandigarh, 250 km | 2.1 | 3.6 | 2.5 |
| Delhi – Ludhiana, 320 km | 2.3 | 5.2 | 2.3 |
| Bikaner – Amritsar, 480 km | 2.1 | 4.0 | 1.6 |
| Mumbai – Pune, 150 km | 1.8 | 2.2 | 0.5 |
| Bengaluru – Mysuru, 140 km | 2.3 | 3.5 | 1.4 |
| Delhi – Bengaluru, 2,090 km | 6.6 | 14.4 | 8.5 |

On the deployed 1-vCPU task, typical regional searches answer in 2–5 s.

### Memory (the 2 GB task)

Very long trips through fog ran the 2 GB task out of memory during testing.
Delhi → Bengaluru with three alternatives restarted the task once; ECS
replaced it in about 3 minutes. The fix is 🧪 **built and tested locally, not
deployed**. It was measured in Docker with the production limits (2 GB, no
swap, 1 CPU):

| | Before | After |
| --- | --- | --- |
| Trips over 1,000 km (e.g. Guwahati – Delhi) | Out of memory, even at 3.5 GB | Refused in ~30 ms with `trip_too_long` |
| 11 mixed trips in a row: memory between requests / peak | 1.08 GB / 1.89 GB | 0.83 GB / 1.14 GB |
| Two bursts of 10 concurrent requests | Out of memory | Peaks 1.53 / 1.45 GB; a few clean 504s, no crash |

The fix has five parts:

- a 1,000 km trip limit;
- long trips (over 500 km) plan one at a time;
- a road-graph cache budget of 300k edges;
- a cap of 500k search pushes;
- memory returned to the OS after each plan.

Every limit can be changed with an environment variable. Details:
[`docs/fog-routing.md` §6](docs/fog-routing.md).

## 11. Limitations and future work

**Limitations (honest list)**

- **Live fog is Open-Meteo only, for now.** The station model has no live
  observations in production ([§4.1](#41-where-the-fog-forecast-comes-from)).
  Where it does answer, it gives only P(visibility < 1 km) within 30 minutes.
  It cannot tell shallow fog from dense fog.
- **A 0.1° grid smooths fog.** Small dense patches (common in river valleys
  and low fields) can be missed or diluted.
- **Severity weights are a policy choice, not calibrated crash risk.** The
  anchors (0.25 at 500 m, 1 at 200 m, 3 at 50 m) follow the IMD categories.
  The app shows the weights so they can be challenged.
- **Fog doesn't slow the predicted travel times** under the deployed model.
  Fog only weighs the choice of route.
- **No traffic data.** Times assume free-flow speeds for each road class.
- **Place search depends on Photon's public server.** It is a free service
  for light use; when it is unreachable or refuses, the app offers its 94
  built-in towns. Small towns can rank poorly.
- **Navigation is simulated.** The app plays a position along the route and
  labels it as simulated; there is no live GPS tracking yet.
- **One small backend task.** With 1 vCPU / 2 GB and one task, there are two
  plan slots. Long trips can be refused or answered with 504 under load
  (the trip-size limit above is not yet deployed).
- **Open-Meteo budget.** The free tier allows about 8,000 places a day. A
  burst of new corridors just after a restart can wait for the per-minute
  allowance.

**Future work**

- 🗺️ Live METAR ingestion, so the station model answers in production.
- 🗺️ IMD AWS stations and INSAT-3D/3DR satellite fog products. The HDF5
  adapter exists and is tested against a generated file, but needs MOSDAC
  access.
- 🗺️ Calibrate severity against crash and visibility records, and learn speed
  reductions in fog.
- 🗺️ Live GPS navigation with off-route detection and rerouting.
- 🗺️ Better small-town search; a self-hosted geocoder.
- 🧪→✅ Deploy the trip-size limit; then scale to more tasks or memory for
  cross-country trips.
- 🗺️ Push alerts when fog is forecast on a saved route.

## 12. Team and acknowledgements

**Team**

| Name | Contributions |
| --- | --- |
| Nikhil Hanumanthu | Initial prototype; fog prediction pipeline and XGBoost model; station-model routing integration; AWS deployment (ECS, ALB, S3, Amplify, Lambda); all-India coverage; fog visualisation, cost breakdown and demo scenarios |
| Ayaan Sheik | Routing engine and `/api/v1/optimize-route`; time-dependent search, alternatives and departure comparison; tiled road store; map-first route planner frontend; Open-Meteo integration and call budget |

Built for **WinterHacks**.

**Acknowledgements**

- **[OpenStreetMap](https://www.openstreetmap.org/copyright) contributors.**
  Road data © OpenStreetMap contributors, under the ODbL. Extracts by
  [Geofabrik](https://www.geofabrik.de).
- **[Open-Meteo](https://open-meteo.com).** Weather forecast API (CC BY 4.0).
- **[Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu),** Iowa
  State University. Archived METAR observations.
- **[OpenFreeMap](https://openfreemap.org)** and
  **[OpenMapTiles](https://openmaptiles.org).** Map tiles and schema.
- **[Photon](https://photon.komoot.io)** by komoot. Geocoding.
- **[MapLibre GL JS](https://maplibre.org).**
- **India Meteorological Department.** The fog intensity categories used for
  the visibility bands.

## License

FogRoute's code is released under the [MIT License](LICENSE). Map and road
data remain under their own licences: OpenStreetMap data under the ODbL, and
Open-Meteo forecasts under CC BY 4.0.

---

*FogRoute gives a forecast-based comparison to help plan a trip. It is not a
safety guarantee. In fog, slow down, use low-beam lights and follow official
advisories.*
