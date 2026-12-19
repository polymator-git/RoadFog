import { placeFromPoint, type Place } from './places'
import type { LatLon } from '../api/types'

// Place search through Photon (OpenStreetMap data, CORS-enabled). Set
// VITE_GEOCODER_URL to another Photon server, or to an empty string to search
// only the towns that ship with the app. The public server is for light use.
const BASE: string = import.meta.env.VITE_GEOCODER_URL ?? 'https://photon.komoot.io'
/** West, south, east, north of the built region (Geofabrik's Northern Zone). */
const REGION = '69.3,23.0,81.1,37.1'

interface Feature {
  geometry: { coordinates: [number, number] }
  properties: { name?: string; street?: string; district?: string; city?: string; county?: string; state?: string; countrycode?: string }
}

function toPlace({ geometry, properties: p }: Feature): Place | null {
  const name = p.name ?? p.street
  if (!name || (p.countrycode && p.countrycode !== 'IN')) return null
  const area = [...new Set([p.district, p.city ?? p.county, p.state].filter((x): x is string => Boolean(x) && x !== name))]
  return { name, area: area.slice(-2).join(', '), lon: geometry.coordinates[0], lat: geometry.coordinates[1] }
}

async function ask(path: string, signal: AbortSignal): Promise<Place[]> {
  const response = await fetch(BASE + path, { signal: AbortSignal.any([signal, AbortSignal.timeout(6000)]) })
  if (!response.ok) throw new Error(`geocoder returned ${response.status}`)
  const body = (await response.json()) as { features: Feature[] }
  return body.features.map(toPlace).filter((x) => x !== null)
}

export const canSearchOnline = BASE !== ''

export const searchOnline = (query: string, signal: AbortSignal): Promise<Place[]> =>
  ask(`/api/?${new URLSearchParams({ q: query, limit: '7', lang: 'en', bbox: REGION, lat: '29.7', lon: '76.9' }).toString()}`, signal)

/** Names a point picked on the map; falls back to the nearest town we know. */
export async function nameOf(at: LatLon): Promise<Place> {
  const fallback = placeFromPoint(at)
  if (!canSearchOnline) return fallback
  try {
    const [found] = await ask(`/reverse?${new URLSearchParams({ lat: String(at.lat), lon: String(at.lon), lang: 'en', radius: '3' }).toString()}`, AbortSignal.timeout(4000))
    return found ? { ...found, lat: fallback.lat, lon: fallback.lon } : fallback
  } catch {
    return fallback
  }
}
