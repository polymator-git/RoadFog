import type { ApiRoute, VisibilityBandId } from '../api/types'

/** [lat, lon] */
export type LatLon = [number, number]

/** What navigation needs of a route: its line and the API's segments along it. */
export interface Followed {
  line: LatLon[]
  api: Pick<ApiRoute, 'drive_s' | 'length_m' | 'segments' | 'departure'>
}

const EARTH_M = 6_371_008.8
const RAD = Math.PI / 180

export function metresBetween([lat1, lon1]: LatLon, [lat2, lon2]: LatLon): number {
  const dLat = (lat2 - lat1) * RAD
  const dLon = (lon2 - lon1) * RAD
  const h = Math.sin(dLat / 2) ** 2 + Math.cos(lat1 * RAD) * Math.cos(lat2 * RAD) * Math.sin(dLon / 2) ** 2
  return 2 * EARTH_M * Math.asin(Math.min(1, Math.sqrt(h)))
}

/** Compass bearing from one point to another, 0-360. */
export function bearing([lat1, lon1]: LatLon, [lat2, lon2]: LatLon): number {
  const y = Math.sin((lon2 - lon1) * RAD) * Math.cos(lat2 * RAD)
  const x = Math.cos(lat1 * RAD) * Math.sin(lat2 * RAD) - Math.sin(lat1 * RAD) * Math.cos(lat2 * RAD) * Math.cos((lon2 - lon1) * RAD)
  return (Math.atan2(y, x) / RAD + 360) % 360
}

/** Metres along the line to each of its points. */
export function cumulative(line: LatLon[]): number[] {
  const out = [0]
  for (let i = 1; i < line.length; i++) out.push(out[i - 1] + metresBetween(line[i - 1], line[i]))
  return out
}

export interface Snap {
  /** Index of the line's piece the point is nearest to (from point i to i + 1). */
  piece: number
  /** How far along that piece, 0-1. */
  t: number
  /** Metres from the point to the line. */
  offM: number
  /** Metres along the line to the nearest place on it. */
  alongM: number
  at: LatLon
}

/** The nearest place on the line, on a flat projection around the point (exact enough within kilometres). */
export function snapToLine(line: LatLon[], point: LatLon, along: number[] = cumulative(line)): Snap {
  const k = Math.cos(point[0] * RAD)
  const x = (p: LatLon) => (p[1] - point[1]) * RAD * EARTH_M * k
  const y = (p: LatLon) => (p[0] - point[0]) * RAD * EARTH_M
  let best: Snap = { piece: 0, t: 0, offM: Infinity, alongM: 0, at: line[0] }
  if (line.length === 1) return { ...best, offM: metresBetween(line[0], point) }
  for (let i = 0; i < line.length - 1; i++) {
    const ax = x(line[i]), ay = y(line[i])
    const dx = x(line[i + 1]) - ax, dy = y(line[i + 1]) - ay
    const length2 = dx * dx + dy * dy
    const t = length2 === 0 ? 0 : Math.max(0, Math.min(1, -(ax * dx + ay * dy) / length2))
    const off = Math.hypot(ax + t * dx, ay + t * dy)
    if (off < best.offM) {
      const at: LatLon = [line[i][0] + t * (line[i + 1][0] - line[i][0]), line[i][1] + t * (line[i + 1][1] - line[i][1])]
      best = { piece: i, t, offM: off, alongM: along[i] + t * (along[i + 1] - along[i]), at }
    }
  }
  return best
}

export interface Progress {
  snap: Snap
  remainingM: number
  /** From the plan's own segment times (which include forecast fog slowing), not from live traffic. */
  remainingS: number
  road: string | null
  /** The next road with another name, and how far ahead it starts. */
  next: { name: string; inM: number } | null
  /** Visibility band forecast where the vehicle is now, when the route has one. */
  band: VisibilityBandId | 'unknown' | null
  arrived: boolean
}

/** Within this of the end, or the fix's accuracy if larger (up to the cap), is arrival. */
export const ARRIVAL_M = 40
const ARRIVAL_CAP_M = 80

/** Where on the route a position is, and what is left of it. */
export function progressOn(route: Followed, point: LatLon, accuracyM: number | null = null, along: number[] = cumulative(route.line)): Progress {
  const snap = snapToLine(route.line, point, along)
  const total = along.at(-1) ?? 0
  const remainingM = Math.max(0, total - snap.alongM)
  const segments = route.api.segments ?? []
  // Segment k covers the line from its geometry_start to the next one's.
  let k = -1
  for (let j = 0; j < segments.length; j++) if (segments[j].geometry_start <= snap.piece) k = j
  let remainingS: number
  if (k < 0) {
    remainingS = total > 0 ? (route.api.drive_s * remainingM) / total : 0
  } else {
    const from = along[segments[k].geometry_start] ?? 0
    const to = k + 1 < segments.length ? (along[segments[k + 1].geometry_start] ?? total) : total
    const share = to > from ? Math.min(1, Math.max(0, (to - snap.alongM) / (to - from))) : 0
    remainingS = share * segments[k].duration_s
    for (let j = k + 1; j < segments.length; j++) remainingS += segments[j].duration_s
  }
  const road = k >= 0 ? segments[k].name : null
  let next: Progress['next'] = null
  for (let j = k + 1; j < segments.length; j++) {
    const name = segments[j].name
    if (name && name !== road) {
      next = { name, inM: Math.max(0, (along[segments[j].geometry_start] ?? total) - snap.alongM) }
      break
    }
  }
  const reach = Math.min(ARRIVAL_CAP_M, Math.max(ARRIVAL_M, accuracyM ?? 0))
  return {
    snap,
    remainingM,
    remainingS,
    road,
    next,
    band: k >= 0 ? (segments[k].visibility_band ?? null) : null,
    arrived: remainingM <= reach && metresBetween(point, route.line.at(-1)!) <= reach,
  }
}

/** The point the given distance along the line, and the bearing of the line there. */
export function pointAlong(line: LatLon[], along: number[], metres: number): { at: LatLon; heading: number } {
  const total = along.at(-1) ?? 0
  const m = Math.max(0, Math.min(total, metres))
  let i = 0
  while (i < along.length - 2 && along[i + 1] < m) i++
  const span = along[i + 1] - along[i]
  const t = span > 0 ? (m - along[i]) / span : 0
  const [a, b] = [line[i], line[Math.min(i + 1, line.length - 1)]]
  return { at: [a[0] + t * (b[0] - a[0]), a[1] + t * (b[1] - a[1])], heading: bearing(a, b) }
}

/** A point this many metres to the right of a heading (negative: to the left). */
export function offsetSideways([lat, lon]: LatLon, headingDeg: number, metres: number): LatLon {
  const right = (headingDeg + 90) * RAD
  return [lat + ((metres * Math.cos(right)) / EARTH_M) / RAD, lon + ((metres * Math.sin(right)) / (EARTH_M * Math.cos(lat * RAD))) / RAD]
}
