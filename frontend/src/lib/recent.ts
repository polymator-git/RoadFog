import type { Place } from './places'

// Trips planned in this browser, so a repeat drive is one tap. Never sent anywhere.

const KEY = 'fogroute.recent.v1'
const KEPT = 3

export interface RecentTrip {
  origin: Place
  destination: Place
}

const keyOf = ({ origin, destination }: RecentTrip) => `${origin.lat},${origin.lon}>${destination.lat},${destination.lon}`

export function recentTrips(): RecentTrip[] {
  try {
    const saved = JSON.parse(localStorage.getItem(KEY) ?? '[]') as RecentTrip[]
    return saved.filter((t) => t.origin?.name && t.destination?.name)
  } catch {
    return []
  }
}

export function rememberTrip(trip: RecentTrip) {
  const others = recentTrips().filter((t) => keyOf(t) !== keyOf(trip))
  try {
    localStorage.setItem(KEY, JSON.stringify([trip, ...others].slice(0, KEPT)))
  } catch {
    // Private browsing can refuse storage; the trip still works.
  }
}
