import type { LatLon } from '../api/types'

export interface Place extends LatLon {
  name: string
  area: string
}

/**
 * The API has no place search, so common towns ship with the app; anywhere
 * else can be picked on the map. All lie in the built region (Northern India).
 */
export const PLACES: Place[] = [
  { name: 'Delhi', area: 'Connaught Place', lat: 28.6315, lon: 77.2167 },
  { name: 'Chandigarh', area: 'Sector 17', lat: 30.741, lon: 76.7822 },
  { name: 'Ambala', area: 'Haryana', lat: 30.3782, lon: 76.7767 },
  { name: 'Karnal', area: 'Haryana', lat: 29.6857, lon: 76.9905 },
  { name: 'Panipat', area: 'Haryana', lat: 29.3909, lon: 76.9635 },
  { name: 'Sonipat', area: 'Haryana', lat: 28.9931, lon: 77.0151 },
  { name: 'Kurukshetra', area: 'Haryana', lat: 29.9695, lon: 76.8783 },
  { name: 'Gurugram', area: 'Haryana', lat: 28.4595, lon: 77.0266 },
  { name: 'Faridabad', area: 'Haryana', lat: 28.4089, lon: 77.3178 },
  { name: 'Rohtak', area: 'Haryana', lat: 28.8955, lon: 76.6066 },
  { name: 'Gohana', area: 'Haryana', lat: 29.138, lon: 76.702 },
  { name: 'Safidon', area: 'Haryana', lat: 29.406, lon: 76.67 },
  { name: 'Assandh', area: 'Haryana', lat: 29.521, lon: 76.606 },
  { name: 'Jind', area: 'Haryana', lat: 29.3159, lon: 76.3144 },
  { name: 'Kaithal', area: 'Haryana', lat: 29.8015, lon: 76.3996 },
  { name: 'Pehowa', area: 'Haryana', lat: 29.9794, lon: 76.5826 },
  { name: 'Narwana', area: 'Haryana', lat: 29.5996, lon: 76.1193 },
  { name: 'Hisar', area: 'Haryana', lat: 29.1492, lon: 75.7217 },
  { name: 'Sirsa', area: 'Haryana', lat: 29.5349, lon: 75.0289 },
  { name: 'Rewari', area: 'Haryana', lat: 28.1928, lon: 76.6239 },
  { name: 'Yamunanagar', area: 'Haryana', lat: 30.129, lon: 77.2674 },
  { name: 'Panchkula', area: 'Haryana', lat: 30.6942, lon: 76.8606 },
  { name: 'Patiala', area: 'Punjab', lat: 30.3398, lon: 76.3869 },
  { name: 'Rajpura', area: 'Punjab', lat: 30.4842, lon: 76.594 },
  { name: 'Ludhiana', area: 'Punjab', lat: 30.901, lon: 75.8573 },
  { name: 'Jalandhar', area: 'Punjab', lat: 31.326, lon: 75.5762 },
  { name: 'Amritsar', area: 'Punjab', lat: 31.634, lon: 74.8723 },
  { name: 'Bathinda', area: 'Punjab', lat: 30.211, lon: 74.9455 },
  { name: 'Pathankot', area: 'Punjab', lat: 32.2643, lon: 75.6421 },
  { name: 'Shimla', area: 'Himachal Pradesh', lat: 31.1048, lon: 77.1734 },
  { name: 'Solan', area: 'Himachal Pradesh', lat: 30.9045, lon: 77.0967 },
  { name: 'Jammu', area: 'Jammu and Kashmir', lat: 32.7266, lon: 74.857 },
  { name: 'Jaipur', area: 'Rajasthan', lat: 26.9124, lon: 75.7873 },
  { name: 'Alwar', area: 'Rajasthan', lat: 27.553, lon: 76.6346 },
  { name: 'Ajmer', area: 'Rajasthan', lat: 26.4499, lon: 74.6399 },
  { name: 'Bikaner', area: 'Rajasthan', lat: 28.0229, lon: 73.3119 },
]

export function metresBetween(a: LatLon, b: LatLon): number {
  const rad = Math.PI / 180
  const x = (b.lon - a.lon) * rad * Math.cos(((a.lat + b.lat) / 2) * rad)
  const y = (b.lat - a.lat) * rad
  return Math.hypot(x, y) * 6_371_000
}

export function nearestPlace(point: LatLon, withinM: number): Place | null {
  let best: Place | null = null
  let bestDistance = withinM
  for (const place of PLACES) {
    const d = metresBetween(point, place)
    if (d < bestDistance) {
      best = place
      bestDistance = d
    }
  }
  return best
}

export function placeFromPoint(point: LatLon, name?: string): Place {
  const near = nearestPlace(point, 15_000)
  const coordinates = `${point.lat.toFixed(4)}, ${point.lon.toFixed(4)}`
  return {
    lat: Number(point.lat.toFixed(5)),
    lon: Number(point.lon.toFixed(5)),
    name: name ?? (near ? `Point near ${near.name}` : 'Point on map'),
    area: coordinates,
  }
}

export function searchPlaces(query: string): Place[] {
  const q = query.trim().toLowerCase()
  if (!q) return PLACES.slice(0, 6)
  const starts = PLACES.filter((p) => p.name.toLowerCase().startsWith(q))
  const contains = PLACES.filter((p) => !starts.includes(p) && `${p.name} ${p.area}`.toLowerCase().includes(q))
  return [...starts, ...contains].slice(0, 7)
}
