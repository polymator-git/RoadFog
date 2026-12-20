import { demoFogPatches } from '../lib/demoFog'
import { ApiError, errorFromBody } from './errors'
import type {
  FogPatch, ForecastFieldResponse, LatLon, NavigationFix, NavigationStart, NavigationStarted, NavigationUpdate,
  OptimizeRequest, OptimizeResponse, RoutingStatus, ScenarioCatalogue,
} from './types'

export interface Plan {
  response: OptimizeResponse
  /**
   * The fog over the whole map and time, when it is known. The API answers only
   * along routes, so today that is just the synthetic scenario this app sent.
   * With a real model it is null, and the interface must not invent one.
   */
  field: FogPatch[] | null
}

/** What the interface needs from a routing backend. */
export interface RoutingClient {
  optimize(request: OptimizeRequest, signal: AbortSignal): Promise<Plan>
  prewarm(origin: LatLon, destination: LatLon): void
  /** Clouds and fog over an area (south, west, north, east) between two times. */
  weather(area: [number, number, number, number], start: string, end: string, signal: AbortSignal): Promise<ForecastFieldResponse>
  /** The simulated fog scenarios the server can route through, if any. */
  scenarios?(signal: AbortSignal): Promise<ScenarioCatalogue>
  navigation?: NavigationApi
}

/** Trip monitoring on the server: it checks positions against the route and replans. */
export interface NavigationApi {
  start(body: NavigationStart): Promise<NavigationStarted>
  location(sessionId: string, fix: NavigationFix): Promise<NavigationUpdate>
  stop(sessionId: string): Promise<void>
}

// Same-origin /api by default (Vite dev server, Vercel). A host without a
// server-side proxy (Amplify) builds with VITE_API_BASE set to the proxy's own
// HTTPS address. It is public; the backend secret never comes near the browser.
const BASE = `${(import.meta.env.VITE_API_BASE ?? '').replace(/\/+$/, '')}/api/v1`
/** The server answers within time_budget_s + 10 s; allow a little more for the network. */
const GRACE_MS = 15_000
/** The server's own default search budget, which a navigation replan uses. */
const TIME_BUDGET_MS = 60_000

async function request<T>(path: string, init: RequestInit, timeoutMs: number, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(timeoutMs)
  let response: Response
  let body: unknown
  try {
    response = await fetch(BASE + path, { ...init, signal: signal ? AbortSignal.any([signal, timeout]) : timeout })
    body = await response.json().catch((error: unknown) => {
      if (error instanceof SyntaxError) return null
      throw error
    })
  } catch (error) {
    if (signal?.aborted) throw error
    if (timeout.aborted) throw new ApiError('timeout', 'The routing server took too long.')
    throw new ApiError('unreachable', 'The routing server is not reachable.')
  }
  if (!response.ok) throw errorFromBody(response.status, body)
  if (body === null) throw new ApiError('server', 'The routing server sent an unreadable answer.')
  return body as T
}

const post = (body: unknown): RequestInit => ({
  method: 'POST',
  headers: { 'content-type': 'application/json' },
  body: JSON.stringify(body),
})

/** Keeps one scenario for a trip, so one departure is judged against the same fog as its window. */
function scenarioKeeper() {
  let kept: { key: string; from: string; to: string; patches: FogPatch[] } | null = null
  return ({ origin, destination, departure_time: from, latest_departure: to = from }: OptimizeRequest): FogPatch[] => {
    const key = JSON.stringify([origin, destination])
    if (kept?.key !== key || Date.parse(from) < Date.parse(kept.from) || Date.parse(to) > Date.parse(kept.to)) {
      kept = { key, from, to, patches: demoFogPatches(origin, destination, from, to) }
    }
    return kept.patches
  }
}

const WEATHER_KEPT_MS = 10 * 60_000

export function createHttpClient(): RoutingClient {
  const weather = new Map<string, { at: number; answer: ForecastFieldResponse }>()
  let status: RoutingStatus | null = null
  const scenario = scenarioKeeper()

  /**
   * A registered fog model is used as it is. While the server only has its
   * synthetic mock, the request carries sample fog, and the response marks
   * itself `synthetic_exposure`, which the interface always shows.
   */
  async function samplePatches(body: OptimizeRequest, signal: AbortSignal): Promise<FogPatch[] | null> {
    status ??= await request<RoutingStatus>('/routing/status', {}, 10_000, signal)
    if (!status.synthetic_exposure_models.includes(status.default_exposure_model)) return null
    if (!status.synthetic_exposure_allowed) {
      throw new ApiError('no_forecast_model', 'This server has no fog forecast model.')
    }
    return scenario(body)
  }

  return {
    async optimize(body, signal) {
      // A named simulation is sent as it is; it is never a stand-in for a forecast.
      const patches = body.exposure?.model ? null : await samplePatches(body, signal)
      const full = patches ? { ...body, exposure: { patches } } : body
      const response = await request<OptimizeResponse>('/optimize-route', post(full), body.options.time_budget_s * 1000 + GRACE_MS, signal)
      return { response, field: response.synthetic_exposure ? patches : null }
    },
    async weather([south, west, north, east], start, end, signal) {
      const query = new URLSearchParams({ south: String(south), west: String(west), north: String(north), east: String(east), start, end }).toString()
      const kept = weather.get(query)
      if (kept && Date.now() - kept.at < WEATHER_KEPT_MS) return kept.answer
      const answer = await request<ForecastFieldResponse>(`/forecast/field?${query}`, {}, 20_000, signal)
      if (answer.status === 'ok' && !answer.stale) {
        if (weather.size >= 8) weather.delete(weather.keys().next().value!)
        weather.set(query, { at: Date.now(), answer })
      }
      return answer
    },
    scenarios(signal) {
      return request<ScenarioCatalogue>('/demo/scenarios', {}, 10_000, signal)
    },
    navigation: {
      start: (body) => request<NavigationStarted>('/navigation/start', post(body), 20_000),
      // A replan from here can take a full search.
      location: (id, fix) =>
        request<NavigationUpdate>(`/navigation/${encodeURIComponent(id)}/location`, post(fix), TIME_BUDGET_MS + GRACE_MS),
      stop: async (id) => {
        await request(`/navigation/${encodeURIComponent(id)}`, { method: 'DELETE' }, 10_000).catch(() => undefined)
      },
    },
    prewarm(origin, destination) {
      // Only speeds up the next search, so a failure here is not worth reporting.
      request('/routing/prewarm', post({ origin, destination }), 120_000).catch(() => undefined)
    },
  }
}
