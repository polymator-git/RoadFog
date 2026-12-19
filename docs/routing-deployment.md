# Routing engine deployment

Requirements for running the routing API (`backend/`) on AWS or any Linux host.

## Runtime

- Python 3.13 with the pinned `backend/requirements.txt`; `uvicorn main:app`.
- `osmium` is only needed to build road stores, and `osmnx` only for the optional Overpass path.

## Road data

- Each region is one read-only SQLite store, `stores/<region>.v2.sqlite`
  (0.2 GB for the Northern Zone of India, 1.3 GB for `india`, the whole country).
  The OSM extract it is built from is only needed for rebuilding.
  Stores of the first format (`<region>.sqlite`) are no longer read: build them
  again, then delete them.
- Build stores offline with `python -m pathfinding.ingest <region-id>` and
  upload them. The command downloads the extract, works in files next to the
  store, and publishes the store only once it passes its checks; a store already
  there stays in use until then. `india` downloads 1.7 GB and took 26 minutes on
  a laptop with a hard disk; `india-northern` took 3. Keep 12 GB of disk and, for
  `india`, 4.1 GB of memory free. To cap the memory, use
  `systemd-run --user --scope -p MemoryMax=5G -p MemorySwapMax=0 python -m pathfinding.ingest india`. Regions are listed in `backend/pathfinding/regions.toml`; more
  coverage means more stores, not code changes. A route must start and end
  in one region; where several hold both ends, the smallest is used.
- Keep stores on a block volume (EBS gp3 or instance storage), not an S3 or
  network mount. A corridor is read as a few dozen to a few hundred blocks that
  lie near each other in the file, so a hard disk is workable. Keep the
  master copy in S3 in the deployment region and sync it to the volume at boot.
- A rebuilt store gets a new `built_at`, which invalidates cached graphs automatically.

## Weather forecasts

The free Open-Meteo service allows 600 places a minute, 5,000 an hour and 10,000
a day per address. A new corridor asks for one place per 0.1° square on its
roads: about 140 for Bikaner–Amritsar, 270 for Delhi–Ludhiana, at most about 500 for trips
across the country, whose squares are larger (`coverage.forecast.grid_deg`).
That is some 40–70 new corridors a day. Past the limit, routes are still
returned, with unknown fog and no recommendation. A public service needs a paid plan.

## Configuration

Environment variables, which may also be set in `backend/.env` (see
`backend/.env.example`). Real environment variables win.

| Variable | Default | Notes |
|---|---|---|
| `FOGROUTE_DATA_DIR` | `~/.local/share/fogroute` | Holds `stores/`. A configured directory is never created, so a missing volume gives 503 rather than filling the root disk |
| `FOGROUTE_CACHE_DIR` | `~/.cache/fogroute` | Small caches on local disk |
| `FOGROUTE_CORS_ORIGINS` | `http://localhost:3000,http://localhost:5173` | Comma-separated browser origins; set the deployed frontend's origin |
| `FOGROUTE_GRAPH_CACHE` | 3 | Corridor graphs kept in memory per worker |
| `FOGROUTE_MAX_CONCURRENT_PLANS` | 2 | Plans computed at once per worker; others queue |
| `FOGROUTE_DEFAULT_EXPOSURE_MODEL` | `open_meteo` | Model used when a request names none. `synthetic` is for demos and tests only |
| `FOGROUTE_FOG_INDEX` | `visibility` | Exposure index of `open_meteo`: `visibility` or `combined` |
| `FOGROUTE_VISIBILITY_SPEEDS` | 1 | Set 0 to keep free-flow speeds in fog |
| `FOGROUTE_FORECAST_CELL_DEG` | 0.1 | Forecast grid; smaller cells use more of the Open-Meteo quota |
| `FOGROUTE_METAR_CSV` | `backend/data/raw/iem_metar/METAR_2025_2026.csv` | Observations for the station model; without them it answers 503 |
| `FOGROUTE_INSAT_*` | unset | Optional satellite product; see `satellite_from_env` in `pathfinding/environment.py` |
| `FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE` | 0 | Set 1 to allow mock fog data in demos and tests; refused otherwise (422) |
| `FOGROUTE_READ_AHEAD` | 0 | Set 1 to read the road stores into the page cache in the background at start-up. Only useful on a hard disk, and if the stores fit into free memory |

## Memory and CPU

Process memory after loading one corridor graph:

| Corridor | Edges | RSS |
|---|---|---|
| none | | 105 MB |
| Panipat–Karnal | 75k | 150 MB |
| Delhi–Panipat | 115k | 192 MB |
| Delhi–Chandigarh | 158k | 223 MB |
| Delhi–Ludhiana | 207k | 258 MB |

Between ends more than 150 km away a corridor holds only secondary roads and
bigger, and beyond 400 km only primary roads and bigger, so Delhi–Bengaluru
(2,090 km) has 691k edges.

- Planning needs memory on top of that: the process peaks at 0.8 GB over three
  fresh 250–480 km requests with a departure window. Budget about 1.5 GB per
  worker for three cached corridors and two plans at once, or 4 GB if trips across
  the country are expected: one through a night of fog peaks at 2.8 GB. Each worker has its
  own cache, so memory scales with the number of workers.
- Searches are CPU-bound Python. Scale with workers or instances at about
  one vCPU each; a 2-vCPU, 8 GB instance with two workers fits the demo.
- Corridors are capped at 1.5 million road segments. Longer trips are refused
  with `graph_too_large` instead of exhausting memory.

## Prewarming

The first request on a corridor loads its roads and forecast (2–3 s more than a repeat). After start-up, call `POST /api/v1/routing/prewarm`
for each demo origin–destination pair, on every worker, since caches are per
process. Nearby endpoints share a cached graph: corridors are anchored to a
0.01° grid.

## Timeouts and concurrency

- A plan stops searching after `time_budget_s` and reports the truncation.
  The budget is soft: graph loading is bounded by size, not time.
- HTTP answers 504 after `time_budget_s` + 10 s. The timeout cancels the
  computation cooperatively: searches stop at their next check. A corridor
  load or lower-bound computation already running finishes first. The
  computation keeps its concurrency slot until it has actually stopped.
- Load balancer idle timeout: at least the largest `time_budget_s` clients use, plus 10 s.

## Exposure

`open_meteo`, a real weather forecast scored with heuristic indices, is
registered at start-up and is the default (see
`docs/fog-prediction-interface.md`). If it cannot be reached, exposure is unknown
and nothing is recommended; the server never falls back to synthetic fog.

The server needs outbound HTTPS to `api.open-meteo.com`. Terms of its free
service, checked in December 2026:

- Non-commercial use only. A commercial deployment needs a paid plan.
- Fewer than 600 calls a minute, 5,000 an hour, 10,000 a day and 300,000 a month.
- The data is licensed CC BY 4.0, so the app must credit Open-Meteo. The web
  client does, in its data notice.

Delhi–Chandigarh needs one HTTP request for 202 places. Open-Meteo does not say
whether each place counts as a call, so assume it does: the daily limit then
covers about 49 such downloads. Each worker keeps its own cache for 30 minutes,
and journeys that share cells share their forecasts.

To prepare a demo, load the roads and the forecast ahead of the first request:

```sh
curl -X POST localhost:8000/api/v1/routing/prewarm -H 'content-type: application/json' -d '{
  "origin": {"lat": 28.6139, "lon": 77.2090}, "destination": {"lat": 30.7333, "lon": 76.7794},
  "departure_time": "2026-12-20T06:00:00+05:30", "latest_departure": "2026-12-20T09:00:00+05:30"}'
```

## Health

`GET /` for load balancer health checks. `GET /api/v1/routing/status`
reports regions, storage health, plan slots and cache counters, without
filesystem paths. Full storage diagnostics, including paths, are available
on the host only: `python -m pathfinding.storage`.
