import type { ApiRoute, ApiSegment, Choices, DepartureOption, ForecastInfo, OptimizeResponse, Recommendation } from '../api/types'
import { metresBetween, nearestPlace, PLACES, type Place } from './places'
import { bandOf, isDense, isFog, type FogLevel } from './visibility'

// Turns an API response into what the interface draws: named routes, each split
// into stretches of similar predicted fog.

export type { FogLevel } from './visibility'
export { isFog, LEVEL_HEIGHT, LEVEL_LABEL } from './visibility'

export interface Stretch {
  level: FogLevel
  /** Seconds and metres from departure. */
  startS: number
  endS: number
  startM: number
  endM: number
  /** Range into the route's geometry. */
  from: number
  to: number
  near: Place | null
  road: string | null
  /** Lowest forecast visibility on it, where the model gives one. */
  visibilityM: number | null
}

export interface RouteView {
  id: string
  /** "Recommended", "Fastest" or "Alternative". */
  title: string
  /** "via Panipat and Karnal" */
  name: string
  api: ApiRoute
  line: [number, number][]
  /** Raw runs of one level, for the map. */
  runs: Stretch[]
  /** Runs with very short ones absorbed, for reading. */
  stretches: Stretch[]
  /** Metres of road where fog is predicted at the time of driving it. */
  fogM: number
  /** Metres in dense or very dense fog (visibility under 200 m). */
  denseM: number
  forecast: 'full' | 'partial' | 'none'
}

export interface DepartureAdvice {
  best: DepartureOption
  earliest: DepartureOption
  options: DepartureOption[]
}

export interface JourneyView {
  routes: RouteView[]
  /** The recommended route driven at the earliest departure, when a window was searched. */
  leaveNow: RouteView | null
  recommendedId: string | null
  advice: DepartureAdvice | null
  /** A range of departures was asked for, but no forecast tells them apart. */
  departuresUnknown: boolean
  /** The forecast has been superseded: shown as old, never compared or recommended by. */
  outdated: boolean
  synthetic: boolean
  /** False when the fog model's units have no fixed scale, so levels are relative to this trip. */
  absoluteLevels: boolean
  /** Exposure is fog-risk seconds, on the same scale as travel time, so it can be told in minutes. */
  timeUnits: boolean
  /** Exposure per second that counts as the densest fog. */
  levelScale: number
  notes: string[]
  disclaimer: string
  recommendation: Recommendation | null
  forecast: ForecastInfo | null
  scales: OptimizeResponse['scales']
  choices: Choices | null
}

const ABSORB_BELOW_S = 150

/**
 * A segment's level is the visibility band predicted there, at the time it is
 * driven. Only exposure without a visibility (the synthetic test model) falls
 * back to its rate: the share of the densest fog, at the server's same steps.
 */
export function levelOf(
  segment: Pick<ApiSegment, 'exposure' | 'exposure_status' | 'duration_s' | 'visibility_band' | 'predicted_visibility_m'>,
  scale: number,
): FogLevel {
  if (segment.exposure_status !== 'ok' || segment.exposure === null) return 'unknown'
  if (segment.visibility_band && segment.visibility_band !== 'unknown') return segment.visibility_band
  if (segment.predicted_visibility_m !== undefined && segment.predicted_visibility_m !== null) return bandOf(segment.predicted_visibility_m)
  const intensity = segment.duration_s > 0 ? segment.exposure / segment.duration_s / scale : 0
  if (intensity < 0.05) return 'clear'
  if (intensity < 1 / 3) return 'shallow'
  return intensity < 2 / 3 ? 'moderate' : 'dense'
}

const lower = (a: number | null, b: number | null) => (a === null ? b : b === null ? a : Math.min(a, b))

function toRuns(route: ApiRoute, scale: number): Stretch[] {
  const runs: Stretch[] = []
  const last = (route.geometry?.length ?? 1) - 1
  let s = 0
  let m = 0
  for (const segment of route.segments ?? []) {
    const level = levelOf(segment, scale)
    const seen = segment.predicted_visibility_m ?? null
    const current = runs.at(-1)
    if (current?.level === level) {
      current.endS = s + segment.duration_s
      current.endM = m + segment.length_m
      current.visibilityM = lower(current.visibilityM, seen)
    } else {
      if (current) current.to = segment.geometry_start
      runs.push({
        level,
        startS: s,
        endS: s + segment.duration_s,
        startM: m,
        endM: m + segment.length_m,
        from: segment.geometry_start,
        to: last,
        near: null,
        road: null,
        visibilityM: seen,
      })
    }
    s += segment.duration_s
    m += segment.length_m
  }
  return runs
}

const length = (x: Stretch) => x.endS - x.startS

/**
 * Joins runs too short to be worth a line into their longer neighbour. Runs
 * without a forecast stay: joined to a known one they would pass for it.
 */
function absorbShort(runs: Stretch[]): Stretch[] {
  const out = runs.map((run) => ({ ...run }))
  const known = (x: Stretch | undefined) => x !== undefined && x.level !== 'unknown'
  while (out.length > 1) {
    let i = -1
    for (let j = 0; j < out.length; j++) {
      if (known(out[j]) && (known(out[j - 1]) || known(out[j + 1])) && (i < 0 || length(out[j]) < length(out[i]))) i = j
    }
    if (i < 0 || length(out[i]) >= ABSORB_BELOW_S) break
    const before = known(out[i - 1]) ? out[i - 1] : undefined
    const after = known(out[i + 1]) ? out[i + 1] : undefined
    const into = (!after || (before && length(before) >= length(after)) ? before : after)!
    into.startS = Math.min(into.startS, out[i].startS)
    into.startM = Math.min(into.startM, out[i].startM)
    into.from = Math.min(into.from, out[i].from)
    into.endS = Math.max(into.endS, out[i].endS)
    into.endM = Math.max(into.endM, out[i].endM)
    into.to = Math.max(into.to, out[i].to)
    into.visibilityM = lower(into.visibilityM, out[i].visibilityM)
    out.splice(i, 1)
    for (let j = out.length - 1; j > 0; j--) {
      if (out[j].level !== out[j - 1].level) continue
      out[j - 1].endS = out[j].endS
      out[j - 1].endM = out[j].endM
      out[j - 1].to = out[j].to
      out[j - 1].visibilityM = lower(out[j - 1].visibilityM, out[j].visibilityM)
      out.splice(j, 1)
    }
  }
  return out
}

function describe(stretch: Stretch, route: ApiRoute): Stretch {
  const point = route.geometry?.[Math.floor((stretch.from + stretch.to) / 2)]
  const byRoad = new Map<string, number>()
  for (const segment of route.segments ?? []) {
    if (segment.name && segment.geometry_start >= stretch.from && segment.geometry_start < stretch.to) {
      byRoad.set(segment.name, (byRoad.get(segment.name) ?? 0) + segment.length_m)
    }
  }
  const road = [...byRoad].sort((a, b) => b[1] - a[1])[0]
  return {
    ...stretch,
    near: point ? nearestPlace({ lat: point[0], lon: point[1] }, 25_000) : null,
    road: road && road[1] > (stretch.endM - stretch.startM) / 3 ? road[0] : null,
  }
}

const sum = (items: Stretch[], test: (level: FogLevel) => boolean) =>
  items.reduce((total, x) => total + (test(x.level) ? x.endM - x.startM : 0), 0)

/** `runs` and `stretches` follow from the segments, so a replayed departure can be built the same way. */
export function buildRoute(api: ApiRoute, title: string, scale: number): RouteView {
  const runs = toRuns(api, scale)
  const unknownM = sum(runs, (level) => level === 'unknown')
  return {
    id: api.id,
    title,
    name: '',
    api,
    line: api.geometry ?? [],
    runs,
    stretches: absorbShort(runs).map((stretch) => describe(stretch, api)),
    fogM: sum(runs, isFog),
    denseM: sum(runs, isDense),
    forecast: runs.length === 0 || unknownM > api.length_m * 0.95 ? 'none' : unknownM > 0 ? 'partial' : 'full',
  }
}

/** The longest named road, preferring one the other routes do not use. */
function mainRoad(route: RouteView, routes: RouteView[]): string | null {
  const lengths = (r: RouteView) => {
    const total = new Map<string, number>()
    for (const { name, length_m } of r.api.segments ?? []) if (name) total.set(name, (total.get(name) ?? 0) + length_m)
    return total
  }
  const others = routes.filter((r) => r !== route).map(lengths)
  const own = [...lengths(route)].filter(([, metres]) => metres > 1500).sort((a, b) => b[1] - a[1])
  const special = own.find(([name]) => others.every((o) => (o.get(name) ?? 0) < 500))
  return (special ?? own[0])?.[0] ?? null
}

/** Names each route by the towns it passes that the others do not. */
function nameRoutes(routes: RouteView[]) {
  const passed = routes.map((route) => {
    const sampled = route.line.filter((_, i) => i % 6 === 0)
    const ends = [route.line[0], route.line.at(-1)]
    return PLACES.map((place) => {
      const at = sampled.findIndex(([lat, lon]) => metresBetween({ lat, lon }, place) < 5000)
      const atEnd = ends.some((end) => end && metresBetween({ lat: end[0], lon: end[1] }, place) < 15_000)
      return { place, at: atEnd ? -1 : at }
    })
      .filter((x) => x.at >= 0)
      .sort((a, b) => a.at - b.at)
      .map((x) => x.place.name)
  })
  routes.forEach((route, i) => {
    const own = passed[i].filter((name) => passed.every((other, j) => j === i || !other.includes(name)))
    const names = own.length > 0 ? own : passed[i]
    const shown = names.length > 2 ? [names[0], names[Math.floor(names.length / 2)]] : names
    const road = shown.length > 0 ? null : mainRoad(route, routes)
    route.name = shown.length > 0 ? `via ${shown.join(' and ')}` : road ? `via ${road}` : 'direct'
  })
  const used = new Set<string>()
  for (const route of routes) {
    const road = used.has(route.name) ? mainRoad(route, routes) : null
    if (road && !used.has(`via ${road}`)) route.name = `via ${road}`
    else if (used.has(route.name)) route.name += ', other roads'
    used.add(route.name)
  }
}

export function buildJourney(response: OptimizeResponse, analysis: OptimizeResponse | null): JourneyView {
  // Synthetic units are fog-seconds (intensity × seconds), so intensity is 0–1.
  // Another model's units may not be; then levels are scaled to this trip's peak.
  const timeUnits = response.objective?.fog_risk_on_time_scale ?? false
  const absolute = timeUnits || response.provenance.exposure.units.includes('fog-seconds')
  const rates = response.routes.flatMap((r) =>
    (r.segments ?? []).map((s) => (s.exposure !== null && s.duration_s > 0 ? s.exposure / s.duration_s : 0)),
  )
  const scale = absolute ? 1 : Math.max(...rates, 1e-9)

  const choices = response.routes.filter((r) => !r.roles.includes('leave_now'))
  const titleOf = (r: ApiRoute) => (r.id === response.recommended ? 'Recommended' : r.roles.includes('fastest') ? 'Fastest' : 'Alternative')
  const routes = choices.map((api) => buildRoute(api, titleOf(api), scale))
  nameRoutes(routes)
  // The recommendation leads every list; the rest follow by driving time.
  routes.sort((a, b) => Number(b.id === response.recommended) - Number(a.id === response.recommended) || a.api.drive_s - b.api.drive_s)
  const now = response.routes.find((r) => r.roles.includes('leave_now'))

  const d = (analysis ?? response).departure_optimisation
  const advice =
    d?.best && d.leave_now && d.options.length > 1
      ? {
          best: d.best,
          earliest: d.leave_now,
          options: d.options.filter((o) => o.arrival !== null).sort((a, b) => a.departure.localeCompare(b.departure)),
        }
      : null

  const cutShort = response.rejected.some((r) => r.reason.includes('truncated'))
  return {
    routes,
    leaveNow: now ? { ...buildRoute(now, 'Earliest departure', scale), name: 'leaving at the earliest time' } : null,
    recommendedId: response.recommended,
    advice,
    departuresUnknown: d?.status === 'no_forecast' || d?.status === 'outdated_forecast',
    outdated: response.forecast?.stale ?? false,
    synthetic: response.synthetic_exposure,
    absoluteLevels: absolute,
    timeUnits,
    levelScale: scale,
    notes: [
      ...(cutShort ? ['The search ran out of time, so there may be other good routes that are not shown.'] : []),
      ...response.warnings.map((w) => w.charAt(0).toUpperCase() + w.slice(1)),
    ],
    disclaimer: response.disclaimer,
    recommendation: response.recommendation ?? null,
    forecast: response.forecast ?? null,
    scales: response.scales,
    choices: response.choices ?? null,
  }
}
