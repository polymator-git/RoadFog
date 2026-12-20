import type { VisibilityBandId } from '../api/types'

// The visibility scale the server routes by (backend pathfinding/visibility.py):
// India Meteorological Department fog categories, starting at the WMO
// definition of fog, visibility below 1 km. The server also sends this scale
// with every answer; these are the same limits, for drawing before one arrives.

export type FogLevel = VisibilityBandId | 'unknown'

export interface BandInfo {
  id: VisibilityBandId
  label: string
  /** "1 km or more" */
  range: string
  /** Visibility below this belongs to this band or a denser one. */
  belowM: number
}

export const BANDS: BandInfo[] = [
  { id: 'clear', label: 'Good visibility', range: '1 km or more', belowM: Infinity },
  { id: 'shallow', label: 'Shallow fog', range: '500 m – 1 km', belowM: 1000 },
  { id: 'moderate', label: 'Moderate fog', range: '200 – 500 m', belowM: 500 },
  { id: 'dense', label: 'Dense fog', range: '50 – 200 m', belowM: 200 },
  { id: 'very_dense', label: 'Very dense fog', range: 'under 50 m', belowM: 50 },
]

export const LOW_VISIBILITY_M = 1000

export const LEVEL_LABEL: Record<FogLevel, string> = {
  ...(Object.fromEntries(BANDS.map((b) => [b.id, b.label])) as Record<VisibilityBandId, string>),
  unknown: 'No forecast',
}

/** Height of each level in a fog strip, so the level never depends on colour alone. */
export const LEVEL_HEIGHT: Record<FogLevel, number> = { clear: 0.12, shallow: 0.35, moderate: 0.58, dense: 0.8, very_dense: 1, unknown: 1 }

/** Order of concern, clearest first. */
export const LEVEL_ORDER: FogLevel[] = ['clear', 'shallow', 'moderate', 'dense', 'very_dense', 'unknown']

export const isFog = (level: FogLevel) => level === 'shallow' || level === 'moderate' || level === 'dense' || level === 'very_dense'
export const isDense = (level: FogLevel) => level === 'dense' || level === 'very_dense'

export function bandOf(visibilityM: number | null | undefined): FogLevel {
  if (visibilityM === null || visibilityM === undefined || !Number.isFinite(visibilityM) || visibilityM < 0) return 'unknown'
  let found: VisibilityBandId = 'clear'
  for (const band of BANDS) if (visibilityM < band.belowM) found = band.id
  return found
}

/** "300 m", "4.7 km", "20 km or more" */
export function metresText(metres: number | null | undefined): string {
  if (metres === null || metres === undefined) return 'unknown'
  if (metres >= 20_000) return 'over 20 km'
  if (metres >= 1000) return `${(metres / 1000).toFixed(metres >= 10_000 ? 0 : 1)} km`
  return `${Math.round(metres / 10) * 10} m`
}
