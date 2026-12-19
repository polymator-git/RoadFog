import { demoFogPatches } from '../lib/demoFog'
import { ApiError, errorFromBody } from './errors'
import type { FogPatch, LatLon, OptimizeRequest, OptimizeResponse, RoutingStatus } from './types'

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
}

const BASE = '/api/v1'
/** The server answers within time_budget_s + 10 s; allow a little more for the network. */
const GRACE_MS = 15_000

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

export function createHttpClient(): RoutingClient {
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
      const patches = await samplePatches(body, signal)
      const full = patches ? { ...body, exposure: { patches } } : body
      const response = await request<OptimizeResponse>('/optimize-route', post(full), body.options.time_budget_s * 1000 + GRACE_MS, signal)
      return { response, field: response.synthetic_exposure ? patches : null }
    },
    prewarm(origin, destination) {
      // Only speeds up the next search, so a failure here is not worth reporting.
      request('/routing/prewarm', post({ origin, destination }), 120_000).catch(() => undefined)
    },
  }
}
