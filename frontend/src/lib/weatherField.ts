import type { ForecastFieldResponse, LatLon } from '../api/types'
import { bandOf, type FogLevel } from './visibility'

// The area forecast behind the map's Clouds and Fog layers: one grid per
// forecast hour. A square without a forecast is never painted, so it cannot
// pass for clear sky or clear road.

export type WeatherKind = 'clouds' | 'fog'

export interface WeatherFrame {
  /** Milliseconds since the epoch. */
  time: number
  values: Record<WeatherKind, (number | null)[]>
}

export interface WeatherField {
  source: ForecastFieldResponse
  frames: WeatherFrame[]
  /** Which layers have anything to show. */
  has: Record<WeatherKind, boolean>
}

const HALF_HOUR = 30 * 60_000

export function readWeather(source: ForecastFieldResponse): WeatherField {
  // Fog is drawn from forecast visibility, on the same scale the routes are coloured by.
  const frames = source.frames.map((f) => ({ time: Date.parse(f.valid_time), values: { clouds: f.cloud_cover_percent, fog: f.visibility_m } }))
  const any = (kind: WeatherKind) => frames.some((f) => f.values[kind].some((x) => x !== null))
  return { source, frames, has: { clouds: any('clouds'), fog: any('fog') } }
}

/** The forecast hour nearest to a moment, as routes are scored; null where the forecast has ended or not begun. */
export const frameAt = (field: WeatherField, time: number): WeatherFrame | null =>
  field.frames.find((f) => time >= f.time - HALF_HOUR && time < f.time + HALF_HOUR) ?? null

/** The visibility band of a forecast visibility, in metres. */
export function fogClass(visibilityM: number | null): FogLevel {
  return bandOf(visibilityM)
}

/** South, west, north, east around some lines, with a margin, on quarter degrees so that similar trips ask alike. */
export function areaAround(lines: [number, number][][], margin = 0.8): [number, number, number, number] | null {
  let [south, west, north, east] = [Infinity, Infinity, -Infinity, -Infinity]
  for (const line of lines)
    for (const [lat, lon] of line) {
      south = Math.min(south, lat)
      north = Math.max(north, lat)
      west = Math.min(west, lon)
      east = Math.max(east, lon)
    }
  if (south === Infinity) return null
  const down = (x: number) => Math.floor((x - margin) * 4) / 4
  const up = (x: number) => Math.ceil((x + margin) * 4) / 4
  return [down(south), down(west), up(north), up(east)]
}

const mercator = (lat: number) => Math.log(Math.tan(Math.PI / 4 + (lat * Math.PI) / 360))
const latitude = (y: number) => (360 / Math.PI) * Math.atan(Math.exp(y)) - 90

/** Corners as MapLibre wants them: top left, top right, bottom right, bottom left, each [lon, lat]. */
export function corners({ grid }: ForecastFieldResponse): [[number, number], [number, number], [number, number], [number, number]] {
  const north = grid.south + grid.rows * grid.step_deg
  const east = grid.west + grid.columns * grid.step_deg
  return [[grid.west, north], [east, north], [east, grid.south], [grid.west, grid.south]]
}

/**
 * Value at each pixel of a picture of the grid, rows from the north and evenly
 * spaced on the map's own projection. Between the middles of known squares it
 * blends; a pixel in a square without a forecast is NaN.
 */
export function resample({ grid }: ForecastFieldResponse, values: (number | null)[], width: number, height: number): Float32Array {
  const { rows, columns, step_deg: step, south } = grid
  const out = new Float32Array(width * height).fill(NaN)
  const top = mercator(south + rows * step)
  const bottom = mercator(south)
  for (let py = 0; py < height; py++) {
    const row = (latitude(top + ((py + 0.5) / height) * (bottom - top)) - south) / step
    for (let px = 0; px < width; px++) {
      const column = ((px + 0.5) / width) * columns
      const own = Math.min(rows - 1, Math.max(0, Math.floor(row))) * columns + Math.min(columns - 1, Math.floor(column))
      if (values[own] === null) continue
      const r0 = Math.floor(row - 0.5)
      const c0 = Math.floor(column - 0.5)
      let sum = 0
      let weight = 0
      for (const r of [r0, r0 + 1])
        for (const c of [c0, c0 + 1]) {
          if (r < 0 || c < 0 || r >= rows || c >= columns) continue
          const value = values[r * columns + c]
          if (value === null) continue
          const w = (1 - Math.abs(row - 0.5 - r)) * (1 - Math.abs(column - 0.5 - c))
          sum += w * value
          weight += w
        }
      out[py * width + px] = weight > 0 ? sum / weight : values[own]!
    }
  }
  return out
}

const FOG_OPACITY: Record<FogLevel, number> = { clear: 0, shallow: 0.3, moderate: 0.55, dense: 0.75, very_dense: 0.9, unknown: 0 }

/** How strongly a value is painted, 0 to 1. Fog goes by class, clouds by how much of the sky they cover. */
export const opacityOf = (kind: WeatherKind, value: number): number =>
  Number.isNaN(value) ? 0 : kind === 'fog' ? FOG_OPACITY[fogClass(value)] : value < 10 ? 0 : (value / 100) * 0.72

const PIXELS_PER_SQUARE = 12
const pictures = new WeakMap<WeatherFrame, Map<string, string>>()

/** The frame as a picture. Each is painted once: playback goes back and forth over the same few. */
export function picture(field: WeatherField, frame: WeatherFrame, kind: WeatherKind, color: string): string {
  const known = pictures.get(frame) ?? new Map<string, string>()
  pictures.set(frame, known)
  const key = kind + color
  const ready = known.get(key)
  if (ready) return ready
  const { rows, columns } = field.source.grid
  const canvas = document.createElement('canvas')
  canvas.width = Math.min(360, columns * PIXELS_PER_SQUARE)
  canvas.height = Math.min(360, rows * PIXELS_PER_SQUARE)
  const context = canvas.getContext('2d')!
  const image = context.createImageData(canvas.width, canvas.height)
  const [r, g, b] = [1, 3, 5].map((i) => parseInt(color.slice(i, i + 2), 16))
  resample(field.source, frame.values[kind], canvas.width, canvas.height).forEach((value, i) =>
    image.data.set([r, g, b, 255 * opacityOf(kind, value)], i * 4),
  )
  context.putImageData(image, 0, 0)
  const url = canvas.toDataURL()
  known.set(key, url)
  return url
}

/** The edge of what the forecast covers: every side of a known square with none behind it. */
export function coverageEdge({ grid }: ForecastFieldResponse, values: (number | null)[]): [LatLon, LatLon][] {
  const { rows, columns, step_deg: step, south, west } = grid
  const known = (r: number, c: number) => r >= 0 && c >= 0 && r < rows && c < columns && values[r * columns + c] !== null
  const at = (r: number, c: number): LatLon => ({ lat: south + r * step, lon: west + c * step })
  const sides: [LatLon, LatLon][] = []
  for (let r = 0; r < rows; r++)
    for (let c = 0; c < columns; c++) {
      if (!known(r, c)) continue
      if (!known(r - 1, c)) sides.push([at(r, c), at(r, c + 1)])
      if (!known(r + 1, c)) sides.push([at(r + 1, c), at(r + 1, c + 1)])
      if (!known(r, c - 1)) sides.push([at(r, c), at(r + 1, c)])
      if (!known(r, c + 1)) sides.push([at(r, c + 1), at(r + 1, c + 1)])
    }
  return sides
}
