# FogRoute

### Navigate smarter. Avoid the fog.

FogRoute is a fog-aware route planner for Indian roads. Most navigation apps
look at the weather now. FogRoute instead asks what visibility will be on each
stretch of road **at the moment the vehicle reaches it**, then balances travel
time against fog exposure to recommend a route. It also explains why that
route was chosen.

**[▶ Live application](https://phase-3-aws-deploy.d3w0iakvp62v8t.amplifyapp.com)** ·
**[GitHub repository](https://github.com/polymator-git/RoadFog)**

<p align="center">
  <img src="docs/images/mobile-route.png" alt="Three routes from Delhi to Chandigarh on the live forecast" width="260">
  <img src="docs/images/fog-visualisation-demo.png" alt="The recommended route going around simulated dense fog near Ambala" width="260">
  <img src="docs/images/navigation-on-route.png" alt="Following a route with a simulated drive" width="260">
</p>

*Left to right: three routes on the live forecast; a route around dense fog
(simulated fog); following a route (simulated drive). Screenshots are of the web
app at phone size, in a drawn phone frame.*

> Fog in FogRoute is a forecast, not an observation. The fog-risk score is a
> comparison score, not a probability of fog or of a crash, and no route is
> ever described as safe.

---

## AWS architecture

All of FogRoute's infrastructure runs in **AWS `ap-south-1` (Mumbai)**.
Weather forecasts, map tiles and place search come from external public
services.

```mermaid
flowchart LR
    user(["Browser<br/>phone or desktop"])

    subgraph aws["AWS ap-south-1 (Mumbai)"]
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
        cw["CloudWatch Logs"]
    end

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
    api -. "logs" .-> cw
    proxy -. "logs" .-> cw
    api -- "hourly forecasts,<br/>budgeted calls" --> om
    user -- "map tiles" --> tiles
    user -- "geocoding" --> photon
```

**Request flow.**

1. The browser loads the app from Amplify. Map tiles come from OpenFreeMap and
   place search from Photon.
2. Route requests go to the Lambda proxy. It adds a secret origin header and
   forwards them to the load balancer.
3. The load balancer passes only requests carrying that header to the FastAPI
   backend on ECS Fargate. It refuses everything else.
4. The backend loads the corridor's roads from its local copy of the India
   road store. It fetches the corridor's forecast (stored and shared between
   requests), runs the search, and returns the routes with their explanation.

The secret lives only in server-side configuration. It is not in the
JavaScript bundle or in this repository.

| Service | Role | Configuration |
| --- | --- | --- |
| **Amplify Hosting** | Hosts the React frontend | Static Vite build, HTTPS with HSTS, single-page-app rewrite, security headers |
| **Lambda + Function URL** | API proxy | Node 22 on arm64, 256 MB, 150 s timeout, CORS limited to the app's origins |
| **Application Load Balancer** | Entry point to the backend | Forwards only requests with the origin header |
| **ECS Fargate** | Runs the FastAPI routing backend | 1 vCPU / 2 GB ARM task; circuit breaker with automatic rollback |
| **ECR** | Stores the backend container image | `fogroute-backend` repository |
| **S3** | Holds the road network and station data | 1.27 GB India road store, copied to the task at start-up |
| **CloudWatch Logs** | Logs from the backend and the proxy | Kept 7 days (backend) and 14 days (proxy) |

---

## The problem

Every winter, dense fog settles over the Indo-Gangetic plain, from Punjab
through Delhi to Bihar, and visibility on highways can fall below 50 m.
Navigation apps route by distance and traffic, so fog catches drivers
unprepared. Fog is hard to plan around for three reasons:

- **Fog changes over time.** Conditions at departure say little about
  conditions three hours later, 200 km down the road.
- **Fog varies across roads.** One highway can be fogbound while a road 10 km
  away is clear.
- **Avoiding fog costs time.** A detour is not free, so the trade-off has to
  be weighed, not guessed.

## The solution

FogRoute deals with each of these:

- **Fog changing over time:** it prices every road segment with the forecast
  for the time the vehicle arrives there.
- **Fog varying across roads:** it compares several routes on genuinely
  different roads.
- **The cost of avoiding fog:** it puts time and fog in one unit (minutes),
  so it can show exactly what a detour costs and what it buys.

---

## Core features

### 1. India-wide routing with alternative routes

FogRoute routes anywhere in India on a road network built from OpenStreetMap.
For every trip it offers up to three routes on substantially different roads,
each with its time, distance and expected fog. It also compares departure
times across a window, so it can say whether leaving later avoids the fog.

Once a route is chosen it can be followed with live GPS navigation (feature 6),
or replayed with "Play forecast", which moves the vehicle along the route on a
forecast clock and shows the conditions it is expected to meet.

<p align="center">
  <img src="docs/images/home.png" alt="Home screen with the map, place search, example trips and fog demos" width="300">
</p>

*The main interface: search for a destination and plan a trip.*

### 2. Forecast-based visibility estimation

Visibility forecasts are sampled along each route for the times it will be
driven and grouped into the IMD fog categories. These are good (≥ 1 km),
shallow, moderate, dense and very dense (< 50 m). A chart shows the expected
visibility from start to finish. Missing forecasts are reported as
*unknown*, never as clear.

<p align="center">
  <img src="docs/images/visibility-profile.png" alt="Visibility chart along the Delhi to Chandigarh route" width="300">
</p>

*Live forecast along Delhi → Chandigarh on 20 December 2026: moderate fog, down
to about 350 m, for 4.4 km near Ambala.*

### 3. Time-dependent, fog-aware optimisation

The route search is a time-dependent A\*. Every search label carries the
exact arrival time at its road segment, so fog that forms after departure is
counted where and when the vehicle meets it, not frozen at the start of the
trip. Time and fog are balanced by a weight the user picks (see
[How it works](#how-fogroute-works)).

**Visibility-dependent speeds.** Where the forecast visibility is too short to
stop within, the search assumes slower driving on that road, at that time.
The cap is the speed whose stopping distance equals the visibility, using
Indian road-design values (IRC:73 / IRC:66: 2.5 s reaction time, friction
0.35), and never above the road's normal speed:

| Visibility | 20 m | 50 m | 100 m | 150 m | 200 m |
| --- | --- | --- | --- | --- | --- |
| Speed cap | 21 km/h | 43 km/h | 68 km/h | 89 km/h | 106 km/h |

So moderate fog and better slow nothing, and dense fog slows the fastest roads
first. These caps are **conservative design assumptions based on stopping
distance, not measured Indian driving behaviour**: real speeds in fog may be
higher or lower, and night-time headlight range, wet roads and heavy
vehicles' longer braking are not modelled. The caps need a visibility figure,
so the station model's outputs, which are probabilities of fog rather than
visibilities, do not currently produce speed caps; Open-Meteo forecasts and
the simulated scenarios do. The slowdown is part of the search itself, not
added afterwards, and each route reports how much time fog adds to it.

### 4. Interactive fog map

Routes are coloured by forecast visibility, and a fog layer shows the forecast
over the map. Tapping any segment shows its visibility, fog intensity,
forecast time, arrival time and road.

<p align="center">
  <img src="docs/images/segment-popup.png" alt="Popup on a dense-fog segment showing 80 m visibility" width="300">
</p>

*The fastest route turns red where it crosses dense fog near Ambala. This view
uses the app's built-in simulated-fog example, labelled in the app as "Simulated
fog, not a forecast". Segment details: visibility, intensity, forecast and arrival time, road and
data source (simulated fog).*

The interface adapts to the screen: phones get a bottom sheet, and wider
windows a side panel.

![Three routes from Delhi to Chandigarh in the desktop layout](docs/images/route-comparison.png)
*The desktop layout (simulated fog).*

### 5. Explainable route comparison

Every recommendation comes with a breakdown for each route:

- travel time;
- fog-risk time;
- minutes driven in visibility under 1 km and under 200 m;
- the worst visibility on the route;
- the total cost.

FogRoute explains in plain words why each route lost and at what fog weight it
would win, and shows which route wins across a range of weights.

<p align="center">
  <img src="docs/images/cost-breakdown.png" alt="Cost table comparing three routes" width="300">
</p>

*The route comparison. A 17-minute detour avoids 30 minutes of fog risk
(simulated fog).*

### 6. Live GPS navigation

"Navigate" follows the chosen route with the device's GPS. The app shows
whether you are on the route, the time and distance left, the current and
next road, the forecast visibility where you are, and the GPS accuracy; the
map shows your position, heading and accuracy. There are **no voice prompts
and no turn-by-turn instructions**.

- **Off-route rerouting without false alarms.** A position counts as off the
  route only beyond 50 m, or 2.5 × its stated GPS accuracy if that is larger.
  Leaving the route takes three such positions in a row over at least 10 s;
  positions less accurate than 100 m are ignored. Only then does the server
  plan a new route from where the vehicle is.
- **Light on the network.** Progress is worked out on the phone. Positions go to
  the server about every 10 s and 100 m on the road, and every 3 s only while
  the vehicle seems to be off it.
- **Simulated drive, kept separate.** For demonstrations, "Simulate drive"
  moves a vehicle along the route at 1–60× the planned speeds, with a button to
  leave the route. It is labelled SIMULATED on the map and in the panel, and
  the server is told the positions are simulated.

<p align="center">
  <img src="docs/images/navigation-reroute.png" alt="Navigation panel after a reroute: on route, rerouted once, 34 minutes and 34 km left" width="300">
</p>

*After leaving the route, navigation replans from the new position. Captured
in headless Chrome at phone size, using the app's "Simulate drive" mode.
Navigation has not yet been tested on a
phone in a moving vehicle.*

---

## How FogRoute works

1. **Retrieve roads and forecasts.** Load the roads in a corridor around the
   trip from the India road store. The corridor is 15% of the straight-line
   distance wide, and longer trips keep only larger road classes. Fetch
   Open-Meteo hourly forecasts for the corridor before any search begins.
2. **Estimate visibility over space and time.** Use forecasts on a 0.1° grid
   in time slots.
3. **Match forecasts to road segments.** Sample each road segment along its
   length.
4. **Estimate arrival times.** A time-dependent A\* search carries the exact
   arrival time at every segment. Its guiding estimate is a reverse Dijkstra
   over free-flow travel time, plus a forecast-aware lower bound. Both are
   admissible: they never overestimate the remaining cost. Very long searches
   may stop once a route is proven within 3% of the best, and say so.
5. **Price time and fog.** Score each segment by its travel time and its fog
   risk at that arrival time. The travel time uses the road's free-flow speed,
   capped where the forecast visibility is too short to stop within (see
   feature 3). Fog risk is counted per minute at free-flow speed, i.e. per
   length of foggy road, so the slowdown is charged once, as time, and not a
   second time as extra fog risk. The search's estimates still never
   overestimate: the caps only lower speeds, and the forecast-aware bound uses
   the best speed any part of the road can have in its time window.
6. **Find and compare routes.** Find the fastest route, compare departure
   times across the window, then find the best-scoring route and alternatives
   on substantially different roads at the chosen departure.

The objective is:

```
cost = travel time + λ × fog-risk time
```

**Fog-risk time** is the time it takes to drive the foggy road at free-flow
speed, weighted by how dense the fog is. The weight rises linearly in
log(visibility) between these points, following the IMD fog categories:

| Visibility | 1 km or more | 500 m | 200 m | 50 m or less |
| --- | --- | --- | --- | --- |
| Weight per minute (at free-flow speed) | 0 | 0.25 | 1 | 3 |

**λ** is the user's priority: Fastest (×0), Mostly time (×0.5), Balanced (×1,
the default), Mostly less fog (×2) or Least fog (×5). At λ = 1, a minute in
200 m fog counts the same as one extra minute of driving. Clear air costs
nothing, so the fastest route wins whenever there is no fog. Because time and fog
share one unit, the choice is linear in λ, so FogRoute can calculate the exact
weight at which another route would win. A detour limit (45 minutes by
default) caps what any weight can buy.

---

## ML and fog prediction

FogRoute includes an **XGBoost station-level fog model**. It uses the last six
hours of METAR observations at an airport to predict whether visibility will
fall below 1 km in the next 30 minutes. It was trained on IEM METAR records
from six North Indian airports: Delhi, Amritsar, Lucknow, Patna, Varanasi and
Gaya. Training, validation and testing are split by date, so the model is
always tested on years after those it learned from.

The model is wired into routing: it answers near stations, and everywhere else
the question passes to Open-Meteo. The two sources are never blended. The
station model needs observations from the last 30 minutes, and live METAR
ingestion is not connected yet. So **Open-Meteo is the current production
forecast source**, and the app labels it as such.

---

## Technology stack

| Area | Technologies |
| --- | --- |
| **Frontend** | React 19, TypeScript, Vite, MapLibre GL |
| **Backend** | Python 3.13, FastAPI, Uvicorn, Pydantic |
| **ML and data** | XGBoost, pandas, scikit-learn, IEM METAR, Open-Meteo |
| **Routing and geospatial** | OpenStreetMap (Geofabrik extract), osmium, SQLite block store, time-dependent A\*, OpenFreeMap tiles, Photon geocoding |
| **Cloud infrastructure** | AWS Amplify, Lambda, Application Load Balancer, ECS Fargate, ECR, S3, CloudWatch |

---

## Results and testing

- **Backend:** 932 tests pass, plus 12 on the real India road store. They
  include checks of the search against an exhaustive search, with and without
  visibility-dependent speeds. One memory test fails only on macOS.
- **Frontend:** 231 tests pass; type-checking and linting are clean.
- **Live app:** tested in headless Chrome on desktop and on a 412 px phone
  screen, covering search, routes, map colours, popups, the route comparison
  and the visibility chart. No console errors.
- **Navigation:** tested in headless Chrome with emulated GPS positions: GPS
  wander near the road, weak signal, leaving the route and rerouting, the
  simulated drive, and refused location permission. Not yet tested on a phone
  in a vehicle.
- **Response time:** typical regional routes come back in 2–5 seconds on the
  deployed backend, including three routes and a departure-time comparison.
  Visibility-dependent speeds added about 0.4 s to a 4.2 s plan in local
  tests, and up to about 3 s where dense fog lies on fast roads.

Representative routes on the live app:

| Trip | Distance | Fastest time |
| --- | --- | --- |
| Delhi → Agra | 212 km | 2 h 44 min |
| Delhi → Chandigarh | 267 km | 4 h 15 min |
| Delhi → Jaipur | 260 km | 4 h 26 min |
| Agra → Jaipur | 268 km | 3 h 58 min |

---

## Limitations and future improvements

- **Forecast resolution.** The 0.1° forecast grid can smooth out small, dense
  fog patches.
- **Live METAR ingestion.** Connect live observations so the station model
  answers in production.
- **Navigation testing.** GPS navigation has been tested with emulated
  positions only, not on a phone in a moving vehicle. It has no voice or
  turn-by-turn guidance, and sessions are held in the memory of a single
  backend task, so a restart loses them (the app opens a new one).
- **Speeds in fog.** The speed caps are stopping-distance design assumptions,
  not measured Indian driving behaviour, and the station model's probability
  outputs do not produce caps. There is no live traffic data.
- **Small-town search.** Improve geocoding and ranking for smaller places.
- **Scalability.** The backend runs as a single Fargate task (1 vCPU, 2 GB)
  with two concurrent planning slots. To stay within its memory, trips longer
  than 1,000 km in a straight line are refused with a request to plan them in
  stages, and trips over 500 km plan one at a time. Cross-country trips and
  traffic peaks need larger tasks or horizontal scaling.

---

## Team

| Name | Contributions |
| --- | --- |
| Nikhil Hanumanthu | Initial prototype; fog prediction pipeline and XGBoost model; station-model integration; AWS deployment; all-India coverage; fog visualisation and route comparison |
| Ayaan Sheik | Routing engine and API; time-dependent search, alternatives and departure comparison; road store; map-based frontend; Open-Meteo integration |

Built for **WinterHacks**.

## Acknowledgements

- [OpenStreetMap](https://www.openstreetmap.org/copyright) contributors (ODbL),
  with extracts by [Geofabrik](https://www.geofabrik.de)
- [Open-Meteo](https://open-meteo.com) weather forecasts (CC BY 4.0)
- [Iowa Environmental Mesonet](https://mesonet.agron.iastate.edu) METAR archive
- [OpenFreeMap](https://openfreemap.org), [OpenMapTiles](https://openmaptiles.org)
  and [MapLibre](https://maplibre.org) for maps
- [Photon](https://photon.komoot.io) by komoot for geocoding
- India Meteorological Department for the fog intensity categories

## License

Released under the [MIT License](LICENSE). Map and road data remain under
their own licences.
