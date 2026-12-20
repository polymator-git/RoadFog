import type { FogPatch, LatLon } from '../api/types'
import { metresBetween } from './places'
import { addDays, dateOf } from './time'

/**
 * SYNTHETIC fog scenario, used only while the server has no real fog model.
 * It is invented data for trying the interface: banks that sit overnight and
 * thin, shrink and drift after sunrise. The engine receives exactly these
 * patches, so what the map plays back is what the routes were scored on.
 */
interface Bank extends LatLon {
  radiusKm: number
  intensity: number
  /** Local hours: still dense until `full`, gone by `gone`. */
  full: number
  gone: number
}

const BANKS: Bank[] = [
  { lat: 28.95, lon: 77.14, radiusKm: 11, intensity: 0.5, full: 7, gone: 10 },
  { lat: 29.42, lon: 77.04, radiusKm: 15, intensity: 1, full: 8, gone: 12.5 },
  { lat: 29.74, lon: 77.08, radiusKm: 11, intensity: 0.6, full: 8.5, gone: 12 },
  { lat: 30.1, lon: 76.9, radiusKm: 12, intensity: 0.5, full: 8.5, gone: 11.5 },
  { lat: 30.9, lon: 75.85, radiusKm: 14, intensity: 0.7, full: 8.5, gone: 11.5 },
  { lat: 31.33, lon: 75.58, radiusKm: 11, intensity: 0.55, full: 8, gone: 10 },
  { lat: 31.6, lon: 74.95, radiusKm: 16, intensity: 0.95, full: 9, gone: 12.5 },
  { lat: 28.05, lon: 76.45, radiusKm: 12, intensity: 0.6, full: 7.5, gone: 9.5 },
  { lat: 27.1, lon: 75.95, radiusKm: 11, intensity: 0.45, full: 7, gone: 9 },
]

/** Overlapping discs add up, so a bank is denser in the middle than at its edge. */
const LOBES = [
  { north: 0, east: 0, size: 1, strength: 0.45 },
  { north: 0.15, east: 0.1, size: 0.62, strength: 0.3 },
  { north: -0.3, east: -0.25, size: 0.5, strength: 0.25 },
]
/** How a bank shrinks and weakens over the five steps between `full` and `gone`. */
const FADE = [[0.97, 0.84], [0.88, 0.66], [0.76, 0.48], [0.62, 0.31], [0.46, 0.16]]
const STEPS = FADE.length + 2
/** The API's own limit on patches per request. */
const MAX_PATCHES = 100
const NEAR_TRIP_M = 45_000
const LONGEST_DRIVE_H = 10

const clock = (date: string, hours: number) => {
  const minutes = Math.round(hours * 60)
  const pad = (n: number) => String(n).padStart(2, '0')
  return minutes >= 1440 ? `${addDays(date, 1)}T00:00:00+05:30` : `${date}T${pad(Math.floor(minutes / 60))}:${pad(minutes % 60)}:00+05:30`
}

/** Distance from a bank to the straight line of the trip. */
function offLine(bank: LatLon, a: LatLon, b: LatLon): number {
  const squeeze = Math.cos((a.lat * Math.PI) / 180)
  const dx = (b.lon - a.lon) * squeeze
  const dy = b.lat - a.lat
  const along = ((bank.lon - a.lon) * squeeze * dx + (bank.lat - a.lat) * dy) / (dx * dx + dy * dy || 1)
  const t = Math.min(1, Math.max(0, along))
  return metresBetween(bank, { lat: a.lat + dy * t, lon: a.lon + (b.lon - a.lon) * t })
}

export function demoFogPatches(origin: LatLon, destination: LatLon, departure: string, latest = departure): FogPatch[] {
  const lastDate = dateOf(clock(dateOf(latest), Number(latest.slice(11, 13)) + LONGEST_DRIVE_H))
  const dates = [...new Set([dateOf(departure), dateOf(latest), lastDate])]
  const room = Math.floor(MAX_PATCHES / (dates.length * STEPS))
  const near = BANKS.map((bank) => ({ bank, off: offLine(bank, origin, destination) }))
    .filter((x) => x.off < NEAR_TRIP_M)
    .sort((a, b) => a.off - b.off)
    .slice(0, room)
    .map((x) => x.bank)
  const lobes = LOBES.slice(0, Math.max(1, Math.floor(room / Math.max(1, near.length))))

  return dates.flatMap((date) =>
    near.flatMap((bank) => {
      const slot = (bank.gone - bank.full) / FADE.length
      const steps = [
        { from: 0, to: 5, size: 0.9, strength: 0.85 },
        { from: 5, to: bank.full, size: 1, strength: 1 },
        ...FADE.map(([size, strength], i) => ({ from: bank.full + i * slot, to: bank.full + (i + 1) * slot, size, strength })),
      ]
      return steps.flatMap((step, i) =>
        lobes.map((lobe): FogPatch => {
          const km = bank.radiusKm
          const drift = Math.max(0, i - 1) * 0.05
          return {
            lat: Number((bank.lat + ((lobe.north + drift) * km) / 111.2).toFixed(5)),
            lon: Number((bank.lon + ((lobe.east + drift * 1.4) * km) / (111.2 * Math.cos((bank.lat * Math.PI) / 180))).toFixed(5)),
            radius_m: Math.round(km * lobe.size * step.size * 1000),
            intensity: Number((bank.intensity * lobe.strength * step.strength).toFixed(3)),
            start: clock(date, step.from),
            end: clock(date, step.to),
          }
        }),
      )
    }),
  )
}
