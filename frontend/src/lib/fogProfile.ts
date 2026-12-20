import type { ApiRoute, ApiSegment } from '../api/types'
import { clockSince, distance, duration } from './time'
import { bandOf, isFog, LEVEL_LABEL, LOW_VISIBILITY_M, metresText, type FogLevel } from './visibility'

// The fog a driver meets along one route, from the server's per-segment
// forecasts: each one is for the time the vehicle is expected on that segment.

export const segmentLevel = (segment: ApiSegment): FogLevel =>
  segment.exposure_status !== 'ok'
    ? 'unknown'
    : segment.visibility_band && segment.visibility_band !== 'unknown'
      ? segment.visibility_band
      : bandOf(segment.predicted_visibility_m)

export interface SegmentInfo {
  level: FogLevel
  title: string
  rows: [string, string][]
}

/** What a tap on the route says about one segment. */
export function segmentInfo(route: ApiRoute, index: number): SegmentInfo | null {
  const segments = route.segments ?? []
  const segment = segments[index]
  if (!segment) return null
  const level = segmentLevel(segment)
  const before = segments.slice(0, index).reduce((m, s) => m + s.length_m, 0)
  const rows: [string, string][] = []
  if (segment.predicted_visibility_m !== null && segment.predicted_visibility_m !== undefined) {
    rows.push(['Visibility', metresText(segment.predicted_visibility_m)])
  } else if (segment.fog_probability !== null && segment.fog_probability !== undefined) {
    rows.push(['Fog under 1 km', `${Math.round(segment.fog_probability * 100)}% likely`])
  }
  if (segment.fog_risk_rate !== null && segment.fog_risk_rate !== undefined) {
    rows.push(['Fog intensity', `${segment.fog_risk_rate.toFixed(2)} (0 clear – 3 worst)`])
  }
  if (segment.data_valid_time) rows.push(['Forecast for', clockSince(route.departure, segment.data_valid_time)])
  rows.push(['You get here', `${clockSince(route.departure, segment.entry)}, after ${distance(before)}`])
  if (segment.name) rows.push(['Road', segment.name])
  if (segment.data_source) rows.push(['Source', segment.data_source === 'simulated-scenario' ? 'Simulated scenario (not a forecast)' : segment.data_source])
  return { level, title: level === 'unknown' ? 'No forecast here' : LEVEL_LABEL[level], rows }
}

export interface ProfilePoint {
  /** Seconds and metres from departure, at the segment's start and end. */
  startS: number
  endS: number
  startM: number
  endM: number
  visibilityM: number | null
  /** Fog-risk seconds per second driven. */
  rate: number | null
  level: FogLevel
}

/** One point per segment, merging neighbours with the same forecast so a chart stays small. */
export function fogProfile(route: ApiRoute): ProfilePoint[] {
  const out: ProfilePoint[] = []
  let s = 0
  let m = 0
  for (const segment of route.segments ?? []) {
    const level = segmentLevel(segment)
    const visibilityM = segment.predicted_visibility_m ?? null
    const rate = segment.exposure_status === 'ok' ? (segment.fog_risk_rate ?? null) : null
    const last = out.at(-1)
    if (last && last.level === level && last.visibilityM === visibilityM && last.rate === rate) {
      last.endS = s + segment.duration_s
      last.endM = m + segment.length_m
    } else {
      out.push({ startS: s, endS: s + segment.duration_s, startM: m, endM: m + segment.length_m, visibilityM, rate, level })
    }
    s += segment.duration_s
    m += segment.length_m
  }
  return out
}

export interface FogAhead {
  /** Seconds and metres from departure to the first low-visibility stretch; null when there is none. */
  afterS: number
  afterM: number
  level: FogLevel
  visibilityM: number | null
  /** How long and how far the low visibility lasts from there. */
  lastsS: number
  lastsM: number
}

/** The next stretch, from a point on the route, where fog is predicted. */
export function nextFog(profile: ProfilePoint[], fromS = 0): FogAhead | null {
  const start = profile.findIndex((p) => p.endS > fromS && isFog(p.level))
  if (start < 0) return null
  let end = start
  while (end + 1 < profile.length && isFog(profile[end + 1].level)) end++
  const worst = profile.slice(start, end + 1).reduce((a, b) => ((b.visibilityM ?? Infinity) < (a.visibilityM ?? Infinity) ? b : a))
  const first = profile[start]
  return {
    afterS: Math.max(0, first.startS - fromS),
    afterM: first.startM,
    level: worst.level,
    visibilityM: worst.visibilityM,
    lastsS: profile[end].endS - Math.max(first.startS, fromS),
    lastsM: profile[end].endM - first.startM,
  }
}

export const fogAheadText = (ahead: FogAhead | null): string =>
  ahead === null
    ? `No visibility under ${LOW_VISIBILITY_M / 1000} km predicted on this route`
    : `${LEVEL_LABEL[ahead.level]}${ahead.visibilityM !== null ? ` (down to ${metresText(ahead.visibilityM)})` : ''} ${
        ahead.afterS < 60 ? 'from the start' : `in ${duration(ahead.afterS)}, ${distance(ahead.afterM)} from the start`
      }, for ${distance(ahead.lastsM)}`
