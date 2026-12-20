import { describe, expect, it, vi } from 'vitest'
import type { NavigationApi } from '../src/api/client'
import { ApiError } from '../src/api/errors'
import type { ApiSegment, NavigationFix, NavigationUpdate, OptimizeRequest, OptimizeResponse } from '../src/api/types'
import { NavigationController, REPORTING, type NavState } from '../src/lib/navController'
import { cumulative, metresBetween, progressOn, snapToLine, type Followed, type LatLon } from '../src/lib/navProgress'
import { GPS_OPTIONS, gpsSource, SimulatedDrive, type Fix, type PositionSource, type SourceProblem, type Timer } from '../src/lib/positionSource'

// A road due east along latitude 28: 10 km in 1 km steps, as two named roads.
const LINE: LatLon[] = Array.from({ length: 11 }, (_, i) => [28, 77 + (i * 1000) / (111_194.93 * Math.cos((28 * Math.PI) / 180))])
const seg = (geometry_start: number, name: string, duration_s: number): ApiSegment =>
  ({ road_class: 'primary', name, entry: '', exit: '', length_m: 5000, duration_s, exposure: 0, exposure_status: 'ok', geometry_start, visibility_band: 'clear' }) as ApiSegment
const ROUTE: Followed = { line: LINE, api: { drive_s: 600, length_m: 10_000, departure: '2026-12-20T06:00:00+05:30', segments: [seg(0, 'NH 44', 200), seg(5, 'Madhya Marg', 400)] } }
const NEW_ROUTE: Followed = { line: [[28.004, 77.03], [28.0, 77.1]], api: { drive_s: 500, length_m: 7000, departure: '', segments: [] } }

/** A point this many metres north of the road, km along it. */
const at = (km: number, northM = 0): LatLon => [28 + northM / 111_194.93, LINE[0][1] + (km * 1000) / (111_194.93 * Math.cos((28 * Math.PI) / 180))]

describe('progress along the route', () => {
  it('snaps a position onto the road and measures what is left', () => {
    const along = cumulative(LINE)
    expect(along.at(-1)).toBeCloseTo(10_000, -1)
    const snap = snapToLine(LINE, at(2.5, 30), along)
    expect(snap.offM).toBeCloseTo(30, 0)
    expect(snap.alongM).toBeCloseTo(2500, -1)
    const p = progressOn(ROUTE, at(2.5, 30))
    expect(p.remainingM).toBeCloseTo(7500, -1)
    // Half of the first road's 200 s, then all of the second's 400 s.
    expect(p.remainingS).toBeCloseTo(500, 0)
    expect(p.road).toBe('NH 44')
    expect(p.next?.name).toBe('Madhya Marg')
    expect(p.next?.inM).toBeCloseTo(2500, -1)
    expect(p.arrived).toBe(false)
  })

  it('arrives near the end, not merely near the line', () => {
    expect(progressOn(ROUTE, at(9.98)).arrived).toBe(true)
    expect(progressOn(ROUTE, at(9.8)).arrived).toBe(false)
    expect(progressOn(ROUTE, at(10, 500)).arrived).toBe(false)
  })
})

function fakeGeolocation() {
  const watchers: { ok: PositionCallback; fail: PositionErrorCallback; options?: PositionOptions }[] = []
  const geo = {
    watchPosition: vi.fn((ok: PositionCallback, fail: PositionErrorCallback, options?: PositionOptions) => watchers.push({ ok, fail, options }) - 1),
    clearWatch: vi.fn(),
    getCurrentPosition: vi.fn(),
  }
  const position = (lat: number, lon: number, accuracy: number, heading: number | null = null) =>
    ({ coords: { latitude: lat, longitude: lon, accuracy, heading, speed: 12, altitude: null, altitudeAccuracy: null }, timestamp: 1_000 }) as unknown as GeolocationPosition
  const error = (code: number) => ({ code, PERMISSION_DENIED: 1, POSITION_UNAVAILABLE: 2, TIMEOUT: 3, message: '' }) as GeolocationPositionError
  return { geo: geo as unknown as Geolocation, raw: geo, watchers, position, error }
}

describe('the GPS source', () => {
  it('watches with a precise, recent position and passes fixes on unchanged', () => {
    const { geo, watchers, position } = fakeGeolocation()
    const fixes: Fix[] = []
    gpsSource(geo, true).start((f) => fixes.push(f), () => undefined)
    expect(watchers[0].options).toEqual(GPS_OPTIONS)
    expect(GPS_OPTIONS).toMatchObject({ enableHighAccuracy: true, maximumAge: 2000, timeout: 20000 })
    watchers[0].ok(position(28.1, 77.2, 8, Number.NaN))
    expect(fixes).toEqual([{ lat: 28.1, lon: 77.2, accuracyM: 8, headingDeg: null, speedMps: 12, timestamp: 1_000, simulated: false }])
  })

  it('says when permission is refused, and stops watching when told', () => {
    const { geo, raw, watchers, error } = fakeGeolocation()
    const problems: SourceProblem[] = []
    const stop = gpsSource(geo, true).start(() => undefined, (p) => problems.push(p))
    watchers[0].fail(error(1))
    watchers[0].fail(error(3))
    watchers[0].fail(error(2))
    expect(problems).toEqual(['permission_denied', 'timeout', 'unavailable'])
    stop()
    expect(raw.clearWatch).toHaveBeenCalledWith(0)
  })

  it('refuses without a receiver or a secure page, without asking', () => {
    const problems: SourceProblem[] = []
    gpsSource(undefined, true).start(() => undefined, (p) => problems.push(p))
    const { geo, raw } = fakeGeolocation()
    gpsSource(geo, false).start(() => undefined, (p) => problems.push(p))
    expect(problems).toEqual(['unsupported', 'insecure'])
    expect(raw.watchPosition).not.toHaveBeenCalled()
  })
})

function manualTimer() {
  let now = 0
  const ticks: (() => void)[] = []
  const timer: Timer = {
    now: () => now,
    every: (_ms, tick) => {
      ticks.push(tick)
      return () => ticks.splice(ticks.indexOf(tick), 1)
    },
  }
  return { timer, advance: (ms: number) => { now += ms; ticks.forEach((t) => t()) } }
}

describe('the simulated drive', () => {
  it('moves along the route at the plan’s speed times the speedup, and says it is simulated', () => {
    const { timer, advance } = manualTimer()
    const drive = new SimulatedDrive(ROUTE, { speedup: 10, intervalMs: 1000, timer })
    const fixes: Fix[] = []
    drive.start((f) => fixes.push(f))
    for (let s = 0; s < 10; s++) advance(1000) // 100 s of the plan: half of NH 44's 200 s
    expect(fixes.every((f) => f.simulated)).toBe(true)
    expect(metresBetween([fixes[0].lat, fixes[0].lon], LINE[0])).toBeLessThan(1)
    expect(progressOn(ROUTE, [fixes.at(-1)!.lat, fixes.at(-1)!.lon]).snap.alongM).toBeCloseTo(2500, -1)
    expect(fixes.at(-1)!.headingDeg).toBeCloseTo(90, 0)
  })

  it('leaves the road sideways on request and follows a new route', () => {
    const { timer } = manualTimer()
    const drive = new SimulatedDrive(ROUTE, { timer })
    drive.leaveRoute(400)
    const off = drive.position()
    expect(progressOn(ROUTE, [off.lat, off.lon]).snap.offM).toBeCloseTo(400, -1)
    drive.follow(NEW_ROUTE)
    expect(drive.offRoute).toBe(false)
    expect(metresBetween([drive.position().lat, drive.position().lon], NEW_ROUTE.line[0])).toBeLessThan(1)
  })
})

// --- the controller ---

class ManualSource implements PositionSource {
  onFix: ((f: Fix) => void) | null = null
  onProblem: ((p: SourceProblem) => void) | null = null
  stopped = false
  readonly simulated: boolean
  constructor(simulated = false) {
    this.simulated = simulated
  }
  start(onFix: (f: Fix) => void, onProblem: (p: SourceProblem) => void) {
    this.onFix = onFix
    this.onProblem = onProblem
    return () => {
      this.stopped = true
    }
  }
  send(point: LatLon, t: number, accuracyM: number | null = 10) {
    this.onFix!({ lat: point[0], lon: point[1], accuracyM, headingDeg: 90, speedMps: 15, timestamp: t, simulated: this.simulated })
  }
}

type Answer = Partial<NavigationUpdate> | Error

function fakeApi(answers: Answer[] = []) {
  const sent: NavigationFix[] = []
  let sessions = 0
  const api = {
    start: vi.fn(async () => ({ session_id: `s${++sessions}`, simulated: false, following: 'given' as const, warning: null })),
    location: vi.fn(async (_id: string, fix: NavigationFix): Promise<NavigationUpdate> => {
      sent.push(fix)
      const answer = answers.shift() ?? {}
      if (answer instanceof Error) throw answer
      return { session_id: _id, simulated: false, rerouted: false, reason: 'on_route', remaining_route: null, off_route_fixes: 0, ...answer }
    }),
    stop: vi.fn(async () => undefined),
  } satisfies NavigationApi
  return { api, sent }
}

const PLAN = { routes: [], recommended: 'r0' } as unknown as OptimizeResponse
const flush = () => new Promise((resolve) => setTimeout(resolve, 0))

async function navigate(answers: Answer[] = [], simulated = false) {
  const { api, sent } = fakeApi(answers)
  const source = new ManualSource(simulated)
  const states: NavState[] = []
  const controller = new NavigationController({
    api, source, request: {} as OptimizeRequest, route: ROUTE, routeOf: () => NEW_ROUTE, onState: (s) => states.push(s),
  })
  controller.start()
  await flush()
  return { api, sent, source, states, controller, last: () => states.at(-1)! }
}

describe('navigation', () => {
  it('follows the chosen route on the server and labels where positions come from', async () => {
    const real = await navigate()
    expect(real.api.start).toHaveBeenCalledWith(expect.objectContaining({ simulated: false, follow: LINE, refresh_forecast: false }))
    expect(real.last()).toMatchObject({ connected: true, simulated: false })
    const simulated = await navigate([], true)
    expect(simulated.api.start).toHaveBeenCalledWith(expect.objectContaining({ simulated: true }))
    expect(simulated.last().simulated).toBe(true)
  })

  it('sends positions sparingly on the road: after a while and some distance, or a long while', async () => {
    const { source, sent, last } = await navigate()
    const t1 = REPORTING.routineGapMs
    const t2 = t1 + REPORTING.routineGapMs
    const t3 = t1 + REPORTING.maxGapMs
    source.send(at(1), 0)
    await flush()
    source.send(at(1.5), REPORTING.minGapMs) // far, but not long enough on the road
    await flush()
    source.send(at(1.5), t1) // far enough, long enough
    await flush()
    source.send(at(1.52), t2) // 20 m: not worth it yet
    await flush()
    source.send(at(1.52), t3) // standing still, but long enough
    await flush()
    expect(sent.map((f) => Date.parse(f.timestamp))).toEqual([0, t1, t3])
    expect(sent[0]).toMatchObject({ accuracy_m: 10, heading_deg: 90, speed_mps: 15 })
    expect(last().status).toBe('on_route')
    expect(last().progress?.road).toBe('NH 44')
  })

  it('shows but never sends an inaccurate position', async () => {
    const { source, sent, last } = await navigate()
    source.send(at(3, 400), 0, 250)
    await flush()
    expect(sent).toHaveLength(0)
    expect(last().status).toBe('weak_signal')
    expect(last().note).toMatch(/Weak GPS signal \(±250 m\)/)
  })

  it('does not reroute for GPS wander the server finds on the road', async () => {
    const { source, sent, last } = await navigate([{ reason: 'on_route' }, { reason: 'on_route' }, { reason: 'on_route' }])
    for (let k = 0; k < 3; k++) {
      source.send(at(1 + k * 0.15, k % 2 ? 35 : -35), k * REPORTING.routineGapMs, 15) // inside the 50 m threshold
      await flush()
    }
    expect(sent).toHaveLength(3)
    expect(last()).toMatchObject({ status: 'on_route', reroutes: 0, route: ROUTE })
  })

  it('checks a departure from the road with fixes in a row, then follows the new route', async () => {
    const { source, sent, last } = await navigate([
      { reason: 'off_route_unconfirmed', off_route_fixes: 1 },
      { reason: 'off_route_unconfirmed', off_route_fixes: 2 },
      { reason: 'off_route', rerouted: true, remaining_route: PLAN },
    ])
    source.send(at(4, 600), 0)
    await flush()
    expect(last().status).toBe('checking')
    source.send(at(4, 600), REPORTING.minGapMs) // not moved, but checking: sent soon anyway
    await flush()
    source.send(at(4, 600), 2 * REPORTING.minGapMs)
    await flush()
    expect(sent).toHaveLength(3)
    expect(last()).toMatchObject({ status: 'on_route', reroutes: 1, route: NEW_ROUTE })
    expect(last().note).toMatch(/new one from where you are/)
  })

  it('says a slow server is slow, not offline', async () => {
    const { source, last } = await navigate([new ApiError('timeout', 'slow')])
    source.send(at(4, 600), 0)
    await flush()
    expect(last()).toMatchObject({ route: ROUTE, connected: true })
    expect(last().note).toMatch(/did not answer in time/)
  })

  it('keeps guiding on the last route when a replan fails', async () => {
    const { source, last } = await navigate([{ reason: 'replan_failed: origin_snap_failed', off_route_fixes: 3 }])
    source.send(at(4, 600), 0)
    await flush()
    expect(last()).toMatchObject({ route: ROUTE, status: 'checking' })
    expect(last().note).toMatch(/still guiding on the last one/)
  })

  it('carries on offline and reopens a lost session', async () => {
    const { api, source, sent, last } = await navigate([
      new ApiError('unreachable', 'down'),
      new ApiError('not_found', 'gone'),
      { reason: 'on_route' },
    ])
    source.send(at(1), 0)
    await flush()
    expect(last()).toMatchObject({ connected: false, status: 'on_route' })
    expect(last().note).toMatch(/Offline/)
    expect(last().progress?.remainingM).toBeCloseTo(9000, -1) // still guided on the device
    source.send(at(1.5), REPORTING.maxGapMs)
    await flush()
    await flush()
    expect(api.start).toHaveBeenCalledTimes(2)
    expect(sent).toHaveLength(3)
    expect(last()).toMatchObject({ connected: true, status: 'on_route' })
  })

  it('stops on arrival and on request, ending the server session', async () => {
    const arriving = await navigate()
    arriving.source.send(at(9.99), 0)
    await flush()
    expect(arriving.last().status).toBe('arrived')
    expect(arriving.source.stopped).toBe(true)
    expect(arriving.api.stop).toHaveBeenCalledWith('s1')

    const stopping = await navigate()
    stopping.controller.stop()
    stopping.source.onFix?.({ lat: 28, lon: 77.05, accuracyM: 5, headingDeg: null, speedMps: null, timestamp: 0, simulated: false })
    await flush()
    expect(stopping.last().status).toBe('stopped')
    expect(stopping.sent).toHaveLength(0)
    expect(stopping.api.stop).toHaveBeenCalledTimes(1)
  })

  it('stops when location permission is refused, and says so', async () => {
    const { source, last, api } = await navigate()
    source.onProblem!('permission_denied')
    expect(last().status).toBe('denied')
    expect(last().note).toMatch(/permission was refused/)
    expect(api.stop).toHaveBeenCalled()
  })

  it('waits through a brief loss of signal', async () => {
    const { source, last } = await navigate()
    source.onProblem!('timeout')
    expect(last().status).toBe('starting')
    expect(last().note).toMatch(/No position/)
    source.send(at(1), 0)
    await flush()
    expect(last()).toMatchObject({ status: 'on_route', note: null })
  })

  it('reports soon when the device sees the position off the line, before the server counts it', async () => {
    const { source, sent } = await navigate([{ reason: 'on_route' }, { reason: 'off_route_unconfirmed', off_route_fixes: 1 }])
    source.send(at(2), 0)
    await flush()
    source.send(at(2.01, 200), REPORTING.minGapMs) // 200 m off, 10 m on: reported at once
    await flush()
    expect(sent).toHaveLength(2)
  })
})
