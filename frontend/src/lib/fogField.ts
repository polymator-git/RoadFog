import type { ApiRoute, ApiSegment, FogPatch, LatLon } from '../api/types'
import { buildRoute, type RouteView, type Stretch } from './journey'
import { metresBetween } from './places'
import { plusSeconds } from './time'

// Where the vehicle is at a given time, and what a known fog field says about
// any place and time. The field's rule is the routing engine's own: discs that
// are on or off at a moment, adding up where they overlap.

interface Sample {
  lat: number
  lon: number
  /** Seconds and metres from departure. */
  s: number
  m: number
  segment: number
  /** Index into the geometry at or before this point. */
  vertex: number
}

const SPACING_M = 400
const profiles = new WeakMap<ApiRoute, Sample[]>()

/** Points at most 400 m apart along a route, with the time each is reached. */
export function routeProfile(route: ApiRoute): Sample[] {
  const cached = profiles.get(route)
  if (cached) return cached
  const line = route.geometry ?? []
  const segments = route.segments ?? []
  const samples: Sample[] = []
  let s = 0
  let m = 0
  segments.forEach((segment, index) => {
    const from = segment.geometry_start
    const to = segments[index + 1]?.geometry_start ?? line.length - 1
    const gaps: number[] = []
    for (let i = from; i < to; i++) gaps.push(metresBetween(point(line[i]), point(line[i + 1])))
    const total = gaps.reduce((a, b) => a + b, 0) || 1
    let done = 0
    gaps.forEach((gap, k) => {
      const a = line[from + k]
      const b = line[from + k + 1]
      const parts = Math.max(1, Math.ceil(gap / SPACING_M))
      for (let p = 0; p < parts; p++) {
        const share = p / parts
        const along = (done + gap * share) / total
        samples.push({
          lat: a[0] + (b[0] - a[0]) * share,
          lon: a[1] + (b[1] - a[1]) * share,
          s: s + along * segment.duration_s,
          m: m + along * segment.length_m,
          segment: index,
          vertex: from + k,
        })
      }
      done += gap
    })
    s += segment.duration_s
    m += segment.length_m
  })
  const last = line.at(-1)
  if (last && segments.length > 0) samples.push({ lat: last[0], lon: last[1], s, m, segment: segments.length - 1, vertex: line.length - 1 })
  profiles.set(route, samples)
  return samples
}

const point = ([lat, lon]: [number, number]): LatLon => ({ lat, lon })

/** First sample at or after `value` along the sorted key. */
function indexAt(samples: Sample[], key: 's' | 'm', value: number): number {
  let low = 0
  let high = samples.length - 1
  while (low < high) {
    const middle = (low + high) >> 1
    if (samples[middle][key] < value) low = middle + 1
    else high = middle
  }
  return low
}

export interface Moment {
  clock: string
  point: [number, number]
  metres: number
  stretch: Stretch
}

/** Where the vehicle is expected to be `seconds` after departure. */
export function momentAt(route: RouteView, seconds: number): Moment | null {
  const samples = routeProfile(route.api)
  if (samples.length === 0 || route.stretches.length === 0) return null
  const s = Math.min(route.api.drive_s, Math.max(0, seconds))
  const i = indexAt(samples, 's', s)
  const b = samples[i]
  const a = samples[Math.max(0, i - 1)]
  const share = b.s > a.s ? Math.min(1, (s - a.s) / (b.s - a.s)) : 1
  return {
    clock: plusSeconds(route.api.departure, s),
    point: [a.lat + (b.lat - a.lat) * share, a.lon + (b.lon - a.lon) * share],
    metres: a.m + (b.m - a.m) * share,
    stretch: route.stretches.find((x) => s <= x.endS) ?? route.stretches[route.stretches.length - 1],
  }
}

interface Disc extends LatLon {
  radius: number
  intensity: number
  start: number
  end: number
}

export interface FogField {
  patches: FogPatch[]
  discs: Disc[]
}

export const readField = (patches: FogPatch[]): FogField => ({
  patches,
  discs: patches.map((p) => ({ lat: p.lat, lon: p.lon, radius: p.radius_m, intensity: p.intensity, start: Date.parse(p.start), end: Date.parse(p.end) })),
})

export function intensityAt(field: FogField, at: LatLon, time: number): number {
  let total = 0
  for (const disc of field.discs) {
    if (time >= disc.start && time < disc.end && metresBetween(at, disc) <= disc.radius) total += disc.intensity
  }
  return total
}

/**
 * The same road driven at another departure. Drive times do not change (the
 * engine uses free-flow speeds), so only the fog met along the way does.
 */
export function replayRoute(route: RouteView, field: FogField, departure: string, scale: number): RouteView {
  const samples = routeProfile(route.api)
  const original = route.api.segments ?? []
  const start = Date.parse(departure)
  const segments: ApiSegment[] = []
  let total = 0
  for (let i = 0; i + 1 < samples.length; i++) {
    const a = samples[i]
    const b = samples[i + 1]
    const middle = (a.s + b.s) / 2
    const exposure = intensityAt(field, { lat: (a.lat + b.lat) / 2, lon: (a.lon + b.lon) / 2 }, start + middle * 1000) * (b.s - a.s)
    total += exposure
    segments.push({
      road_class: original[a.segment].road_class,
      name: original[a.segment].name,
      entry: plusSeconds(departure, a.s),
      exit: plusSeconds(departure, b.s),
      length_m: b.m - a.m,
      duration_s: b.s - a.s,
      exposure,
      exposure_status: 'ok',
      geometry_start: a.vertex,
    })
  }
  const api: ApiRoute = {
    ...route.api,
    departure,
    arrival: plusSeconds(departure, route.api.drive_s),
    exposure: { ...route.api.exposure, value: total, status: 'ok' },
    segments,
  }
  return { ...buildRoute(api, route.title, scale), name: route.name }
}

/** Fog along one route (rows, from the start) over time (columns), for the time and distance chart. */
export function routeRaster(route: RouteView, field: FogField, from: number, to: number, columns: number, rows: number): Float32Array {
  const samples = routeProfile(route.api)
  const out = new Float32Array(columns * rows)
  const near = field.discs.filter((d) => d.end > from && d.start < to)
  for (let row = 0; row < rows; row++) {
    const here = samples[indexAt(samples, 'm', ((row + 0.5) / rows) * route.api.length_m)]
    for (const disc of near) {
      if (metresBetween(here, disc) > disc.radius) continue
      for (let column = 0; column < columns; column++) {
        const time = from + ((column + 0.5) / columns) * (to - from)
        if (time >= disc.start && time < disc.end) out[row * columns + column] += disc.intensity
      }
    }
  }
  return out
}
