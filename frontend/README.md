# FogRoute web

React and TypeScript client for FogRoute. It plans a drive in India,
compares routes by time and predicted fog, and plays the forecast back along the
route. It works on phones and desktops and follows the system's light or dark theme.

> **Fog is a forecast, not an observation.** The score is a heuristic based on
> Open-Meteo's forecast visibility. It is not a probability, and no route is
> guaranteed safe.

## Setup

You need:

- Node.js 22.13 or later in the 22 line, 24, or 26 and later
- the FogRoute backend with its road data; see
  [routing-deployment.md](../docs/routing-deployment.md)
- a browser with WebGL 2

```sh
cd frontend
npm ci
npm run dev        # http://localhost:5173
```

The interface opens without the backend, but finding routes needs it.

## Connecting to the backend

Start the backend from a Python 3.13 environment with `backend/requirements.txt`
installed:

```sh
cd backend
uvicorn main:app --port 8000
```

The browser only calls `/api` on the server that served the page. The Vite dev
and preview servers forward those calls to the backend, so the backend can stay on
`127.0.0.1`, and no CORS setting is needed.

To change a setting, copy `.env.example` to `.env.local`, which git ignores, and
restart the server.

| Variable | Default | Used | Purpose |
|---|---|---|---|
| `FOGROUTE_API_URL` | `http://127.0.0.1:8000` | When the dev or preview server starts | Where `/api` is forwarded |
| `VITE_GEOCODER_URL` | `https://photon.komoot.io` | At build time, or when the dev server starts | Photon server for place search. Set it to an empty value to offer only the built-in places |

Values that start with `VITE_` end up in the public JavaScript. Never put a secret
in one.

To check the connection through the dev server:

```sh
curl http://localhost:5173/api/v1/routing/status
```

The backend has its own settings, listed in `backend/.env.example`.

## Running on a desktop

Run `npm run dev` and open <http://localhost:5173>. From 900 px wide the trip sits
in a panel beside the map. Narrower windows get the phone layout, with a bottom sheet.

## Running on a phone

1. Put the phone and the computer on the same Wi-Fi.
2. Run `npm run dev:lan`. Vite prints a `Network` address, such as
   `http://192.168.1.20:5173`.
3. Open that address on the phone.

If it does not load, allow TCP port 5173 through the computer's firewall. Some
guest and campus networks also block devices from reaching each other. Use
`dev:lan` only on a network you trust: anyone on it can open the app and reach
the backend through it.

Browsers allow location and sharing only on HTTPS or `localhost`, so "Use my
location" and "Share" are missing on a plain `http://192.168…` address. To test
them on an Android phone, turn on USB debugging, connect it by cable and run:

```sh
adb reverse tcp:5173 tcp:5173
```

Then open `http://localhost:5173` on the phone. On an iPhone, serve the app over HTTPS.

## Production build

```sh
npm ci
npm run build      # type check, then static files in dist/
npm run preview    # serve dist/ at http://localhost:4173 to check it
```

`npm run preview` is for checking a build, not for hosting. To deploy:

- Serve `dist/` from the root of a domain, over HTTPS.
- Forward `/api` on the same domain to the backend. `FOGROUTE_API_URL` has no
  effect on the built files.
- Let the proxy wait at least 65 seconds. A search may use 50 seconds, and the
  server can take up to 10 more to answer.

For example, inside an nginx `server` block:

```nginx
root /var/www/fogroute;

location /api/ {
    proxy_pass http://127.0.0.1:8000;
    proxy_read_timeout 70s;
}
```

## Routing API

The full contract is in [routing-api.md](../docs/routing-api.md). The client is
`src/api/client.ts`, with its types in `src/api/types.ts`. It uses three endpoints:

| Endpoint | When |
|---|---|
| `GET /api/v1/routing/status` | Before the first search, to see whether the server has a real fog model |
| `POST /api/v1/routing/prewarm` | Once both places are set, so the search starts faster. Failures are ignored |
| `POST /api/v1/optimize-route` | To find routes, and the best departure when the trip has a time window |

- `buildRequest` in `src/state/journeyContext.ts` turns the form into a request.
- `src/lib/journey.ts` turns the response into what the interface shows.
- `src/api/errors.ts` sorts failures, and `src/components/Status.tsx` words them.
- Route geometry from the API is `[lat, lon]`. MapLibre wants `[lon, lat]`, so they are
  swapped when the map is drawn.
- When several searches run at once, the server may return fewer alternatives
  within its time limit.

## Where the fog comes from

By default the backend uses the Open-Meteo weather forecast. The app then shows:

- fog along each route, and as a map layer where searches have loaded a forecast
- stretches without a forecast as grey dashes, never in the colour of a clear road
- an "old forecast" notice when the server could not load a newer one, and
  the reason when a forecast is old or missing, such as a used-up allowance
- no recommendation when the fog is not known well enough to compare routes

Open-Meteo data is licensed CC BY 4.0. Keep the credit in the data notice.

### Synthetic fog

For demos and tests without a forecast, start the backend with
`FOGROUTE_DEFAULT_EXPOSURE_MODEL=synthetic` and
`FOGROUTE_ALLOW_SYNTHETIC_EXPOSURE=1`. The app then sends made-up fog
patches from `src/lib/demoFog.ts` with each search.

- The patches are fixed banks around a few places that thin out after sunrise.
  They repeat every day and do not use weather data.
- Only the fog is invented. Roads come from OpenStreetMap, and the routing
  engine really scores each route against the patches.
- The app labels the fog as synthetic wherever the response says
  `synthetic_exposure: true`. Keep those labels.

With either source, the exposure score is uncalibrated. Use it only to compare
routes on the same trip. "No fog predicted" does not mean a road is clear or safe.
See [fog-prediction-interface.md](../docs/fog-prediction-interface.md).

## Tests

```sh
npm test           # unit tests; no backend or network needed
npm run lint
npm run typecheck
```

The tests cover requests, wording, map labels, colour contrast and fog replay. They
compare the app's fog calculations with answers recorded from the routing engine
in `tests/fixtures`. After a change to the sample fog or the engine, record them
again with the backend running on synthetic fog:

```sh
node scripts/record-fixtures.mjs http://127.0.0.1:8000
```

There are no automated browser tests, so check visual changes on a phone and a desktop.

## Outside services

- **OpenFreeMap** serves the map tiles and map fonts.
- **Photon** finds places and names points picked on the map. Typed searches, picked
  points and, if the user shares it, their location are sent there. The public
  server is for light use, so run your own for real traffic.

## Folders

| Folder | Holds |
|---|---|
| `src/api` | Typed client, response types, errors |
| `src/app` | The root component |
| `src/components` | The interface; `Shell.tsx` puts it together |
| `src/design` | Colours and base styles, shared with the map |
| `src/lib` | Journey view model, fog field and replay, wording, places, time |
| `src/map` | Map, its style, labels and controls |
| `src/state` | Trip form, steps, search and selection |
| `scripts` | Recording the test data |
| `tests` | Unit tests and the recorded trip |
