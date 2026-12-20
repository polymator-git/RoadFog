import { cumulative, offsetSideways, pointAlong, type Followed, type LatLon } from './navProgress'

/** One position. `simulated` is true for every position that does not come from a receiver. */
export interface Fix {
  lat: number
  lon: number
  /** 68% radius in metres, as the receiver states it; null when not stated. */
  accuracyM: number | null
  headingDeg: number | null
  speedMps: number | null
  /** Milliseconds since the epoch. */
  timestamp: number
  simulated: boolean
}

export type SourceProblem = 'unsupported' | 'insecure' | 'permission_denied' | 'unavailable' | 'timeout'

export interface PositionSource {
  readonly simulated: boolean
  /** Starts sending positions; returns the way to stop. */
  start(onFix: (fix: Fix) => void, onProblem: (problem: SourceProblem) => void): () => void
}

/**
 * The receiver decides how often positions come; this only asks for a precise
 * one, accepts one up to 2 s old, and reports a timeout after 20 s without one.
 * Nothing polls: the browser calls back when the position changes.
 */
export const GPS_OPTIONS: PositionOptions = { enableHighAccuracy: true, maximumAge: 2_000, timeout: 20_000 }

/** Positions from the device, through the Geolocation API. */
export function gpsSource(geolocation: Geolocation | undefined = globalThis.navigator?.geolocation, secure = globalThis.isSecureContext ?? false): PositionSource {
  return {
    simulated: false,
    start(onFix, onProblem) {
      if (!geolocation) {
        onProblem('unsupported')
        return () => undefined
      }
      if (!secure) {
        // Browsers give positions only to HTTPS pages (and localhost).
        onProblem('insecure')
        return () => undefined
      }
      const id = geolocation.watchPosition(
        ({ coords, timestamp }) =>
          onFix({
            lat: coords.latitude,
            lon: coords.longitude,
            accuracyM: Number.isFinite(coords.accuracy) ? coords.accuracy : null,
            // A heading is only meaningful while moving; some devices send NaN when still.
            headingDeg: coords.heading !== null && Number.isFinite(coords.heading) ? coords.heading : null,
            speedMps: coords.speed !== null && Number.isFinite(coords.speed) ? coords.speed : null,
            timestamp,
            simulated: false,
          }),
        (error) => onProblem(error.code === error.PERMISSION_DENIED ? 'permission_denied' : error.code === error.TIMEOUT ? 'timeout' : 'unavailable'),
        GPS_OPTIONS,
      )
      return () => geolocation.clearWatch(id)
    },
  }
}

export interface Timer {
  now(): number
  every(ms: number, tick: () => void): () => void
}

const realTimer: Timer = {
  now: () => Date.now(),
  every: (ms, tick) => {
    const id = setInterval(tick, ms)
    return () => clearInterval(id)
  },
}

/** Seconds into the drive at each point of the line, from the plan's segment times. */
function timesAlong(route: Followed, along: number[]): number[] {
  const segments = route.api.segments ?? []
  const total = along.at(-1) ?? 0
  if (segments.length === 0 || total === 0) return along.map((m) => (total > 0 ? (route.api.drive_s * m) / total : 0))
  const times = new Array<number>(along.length).fill(0)
  let elapsed = 0
  segments.forEach((segment, k) => {
    const from = segment.geometry_start
    const to = k + 1 < segments.length ? segments[k + 1].geometry_start : along.length - 1
    const span = along[to] - along[from]
    for (let i = from; i <= to; i++) times[i] = elapsed + (span > 0 ? (segment.duration_s * (along[i] - along[from])) / span : 0)
    elapsed += segment.duration_s
  })
  return times
}

/**
 * A simulated drive along the route, at the plan's own speeds times `speedup`,
 * for demonstrations and tests. Every position it sends says `simulated`.
 * `leaveRoute` drives a parallel line beside the road, to show what happens
 * when a driver leaves the route; `follow` continues on a new route.
 */
export class SimulatedDrive implements PositionSource {
  readonly simulated = true
  private line: LatLon[] = []
  private along: number[] = []
  private times: number[] = []
  private elapsed = 0
  private sidewaysM = 0
  private stopTicking: (() => void) | null = null
  speedup: number

  constructor(route: Followed, { speedup = 10, intervalMs = 1_000, timer = realTimer }: { speedup?: number; intervalMs?: number; timer?: Timer } = {}) {
    this.speedup = speedup
    this.intervalMs = intervalMs
    this.timer = timer
    this.follow(route)
  }

  private readonly intervalMs: number
  private readonly timer: Timer

  /** Continue on another route from its start (a replan starts where the vehicle is). */
  follow(route: Followed) {
    this.line = route.line
    this.along = cumulative(route.line)
    this.times = timesAlong(route, this.along)
    this.elapsed = 0
    this.sidewaysM = 0
  }

  /** Drive this far beside the road from now on; 0 rejoins it. */
  leaveRoute(metres = 400) {
    this.sidewaysM = metres
  }

  get offRoute() {
    return this.sidewaysM !== 0
  }

  /** Where the simulated vehicle is now. */
  position(): Fix {
    const total = this.times.at(-1) ?? 0
    const s = Math.min(this.elapsed, total)
    let i = 0
    while (i < this.times.length - 2 && this.times[i + 1] < s) i++
    const span = this.times[i + 1] - this.times[i]
    const metres = this.along[i] + (span > 0 ? ((s - this.times[i]) / span) * (this.along[i + 1] - this.along[i]) : 0)
    const { at, heading } = pointAlong(this.line, this.along, metres)
    const [lat, lon] = this.sidewaysM ? offsetSideways(at, heading, this.sidewaysM) : at
    const speed = span > 0 ? (this.along[i + 1] - this.along[i]) / span : 0
    return { lat, lon, accuracyM: 5, headingDeg: heading, speedMps: s >= total ? 0 : speed, timestamp: this.timer.now(), simulated: true }
  }

  start(onFix: (fix: Fix) => void): () => void {
    this.stopTicking?.()
    onFix(this.position())
    this.stopTicking = this.timer.every(this.intervalMs, () => {
      this.elapsed += (this.intervalMs / 1000) * this.speedup
      onFix(this.position())
    })
    return () => {
      this.stopTicking?.()
      this.stopTicking = null
    }
  }
}
