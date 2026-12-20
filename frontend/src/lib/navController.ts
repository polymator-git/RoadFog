import type { NavigationApi } from '../api/client'
import { ApiError } from '../api/errors'
import type { NavigationUpdate, OptimizeRequest, OptimizeResponse } from '../api/types'
import { cumulative, metresBetween, progressOn, type Followed, type Progress } from './navProgress'
import type { Fix, PositionSource, SourceProblem } from './positionSource'

export type NavStatus =
  | 'starting' // waiting for the first position
  | 'on_route'
  | 'checking' // off the road for one or two fixes: not confirmed yet
  | 'rerouting'
  | 'weak_signal' // the last fix was too inaccurate to judge
  | 'arrived'
  | 'denied' // location permission refused
  | 'no_location' // no receiver, not HTTPS, or none answering
  | 'stopped'

export interface NavState<R extends Followed = Followed> {
  status: NavStatus
  simulated: boolean
  fix: Fix | null
  route: R
  progress: Progress | null
  /** Whether the server holds a session; guidance continues on the device without one. */
  connected: boolean
  reroutes: number
  /** One line about the last thing that went wrong or happened, if worth saying. */
  note: string | null
}

/**
 * When a position goes to the server. The receiver may report every second;
 * progress is worked out on the device, so the server needs a position only
 * now and then on the road, and a few in a row when the vehicle may have left
 * it (it confirms that before replanning).
 */
export const REPORTING = {
  /** Never more often than this. */
  minGapMs: 3_000,
  /** On the road: after this long and this much movement. */
  routineGapMs: 10_000,
  moveM: 100,
  /** At least this often, even standing still, so the session stays alive. */
  maxGapMs: 30_000,
  /** Fixes less accurate than this are shown but not sent: the server would ignore them. */
  poorAccuracyM: 100,
  /** Off the line by more than this (or 2.5 x the stated accuracy) looks like leaving it: report at minGapMs. */
  offRouteM: 50,
} as const

/** Same rule as the server's (navigation.off_route_threshold_m), so the device asks when the server would count. */
export const looksOffRoute = (offM: number, accuracyM: number | null) => offM > Math.max(REPORTING.offRouteM, 2.5 * (accuracyM ?? 0))

export interface ControllerOptions<R extends Followed> {
  api: NavigationApi
  source: PositionSource
  request: OptimizeRequest
  route: R
  /** The route to follow in a new plan: the recommended one. */
  routeOf: (plan: OptimizeResponse) => R | null
  onState: (state: NavState<R>) => void
  /** Ask the server for a newer forecast every few minutes. Off by default: it costs a full plan each time. */
  refreshForecast?: boolean
}

const problemNote: Record<SourceProblem, string> = {
  unsupported: 'This browser cannot share its location.',
  insecure: 'Location needs a secure (HTTPS) page.',
  permission_denied: 'Location permission was refused. Allow it in the browser settings to navigate.',
  unavailable: 'No position from the device yet.',
  timeout: 'No position from the device yet.',
}

export class NavigationController<R extends Followed = Followed> {
  private state: NavState<R>
  private along: number[]
  private session: string | null = null
  private starting: Promise<void> | null = null
  private inFlight = false
  private lastSent: { at: number; fix: Fix } | null = null
  private stopSource: (() => void) | null = null
  private ended = false
  private readonly options: ControllerOptions<R>

  constructor(options: ControllerOptions<R>) {
    this.options = options
    this.state = {
      status: 'starting',
      simulated: options.source.simulated,
      fix: null,
      route: options.route,
      progress: null,
      connected: false,
      reroutes: 0,
      note: null,
    }
    this.along = cumulative(options.route.line)
  }

  get current(): NavState<R> {
    return this.state
  }

  start() {
    this.emit({})
    void this.openSession()
    this.stopSource = this.options.source.start(
      (fix) => this.onFix(fix),
      (problem) => this.onProblem(problem),
    )
  }

  /** Ends guidance and the server session. */
  stop(status: NavStatus = 'stopped') {
    if (this.ended) return
    this.ended = true
    this.stopSource?.()
    this.stopSource = null
    if (this.session) void this.options.api.stop(this.session)
    this.session = null
    this.emit({ status, connected: false, ...(status === 'stopped' || status === 'arrived' ? { note: null } : {}) })
  }

  private emit(patch: Partial<NavState<R>>) {
    this.state = { ...this.state, ...patch }
    this.options.onState(this.state)
  }

  private openSession(): Promise<void> {
    this.starting ??= this.options.api
      .start({
        route: this.options.request,
        simulated: this.options.source.simulated,
        follow: this.state.route.line,
        refresh_forecast: this.options.refreshForecast ?? false,
      })
      .then(
        (started) => {
          if (this.ended) {
            void this.options.api.stop(started.session_id)
            return
          }
          this.session = started.session_id
          this.emit({ connected: true, note: null })
        },
        () => {
          if (!this.ended) this.emit({ connected: false, note: 'Offline: guiding on this device; rerouting resumes when the server answers.' })
        },
      )
      .finally(() => {
        this.starting = null
      })
    return this.starting
  }

  private onProblem(problem: SourceProblem) {
    if (this.ended) return
    if (problem === 'permission_denied' || problem === 'unsupported' || problem === 'insecure') {
      this.emit({ note: problemNote[problem] })
      this.stop(problem === 'permission_denied' ? 'denied' : 'no_location')
      return
    }
    // A timeout or a missing fix is often brief (tunnels, buildings): keep watching.
    this.emit({ note: problemNote[problem], ...(this.state.fix ? {} : { status: 'starting' as const }) })
  }

  private onFix(fix: Fix) {
    if (this.ended) return
    const weak = fix.accuracyM !== null && fix.accuracyM > REPORTING.poorAccuracyM
    const progress = progressOn(this.state.route, [fix.lat, fix.lon], fix.accuracyM, this.along)
    const status: NavStatus =
      this.state.status === 'rerouting' ? 'rerouting' : weak ? 'weak_signal' : this.state.status === 'checking' ? 'checking' : 'on_route'
    // A good fix answers any earlier word about the receiver.
    const stale = this.state.note !== null && (Object.values(problemNote).includes(this.state.note) || this.state.note.startsWith('Weak GPS'))
    this.emit({ fix, progress, status, note: weak ? `Weak GPS signal (±${Math.round(fix.accuracyM!)} m): positions are not used until it improves.` : stale ? null : this.state.note })
    if (progress.arrived && !weak) {
      this.emit({ note: null })
      this.stop('arrived')
      return
    }
    if (!weak && this.due(fix, progress)) void this.report(fix)
  }

  private due(fix: Fix, progress: Progress): boolean {
    if (this.inFlight) return false
    if (!this.lastSent) return true
    const gap = fix.timestamp - this.lastSent.at
    if (gap < REPORTING.minGapMs) return false
    // Possibly off the road: the server needs fixes in a row to confirm it.
    if (this.state.status === 'checking' || looksOffRoute(progress.snap.offM, fix.accuracyM)) return true
    if (gap >= REPORTING.maxGapMs) return true
    return gap >= REPORTING.routineGapMs && metresBetween([fix.lat, fix.lon], [this.lastSent.fix.lat, this.lastSent.fix.lon]) >= REPORTING.moveM
  }

  private async report(fix: Fix) {
    this.inFlight = true
    this.lastSent = { at: fix.timestamp, fix }
    try {
      if (!this.session) await this.openSession()
      if (!this.session || this.ended) return
      let update: NavigationUpdate
      try {
        update = await this.send(fix)
      } catch (error) {
        if (error instanceof ApiError && error.kind === 'not_found') {
          // The server restarted or the session expired: open a new one on the route being followed.
          this.session = null
          await this.openSession()
          if (!this.session) return
          update = await this.send(fix)
        } else throw error
      }
      this.apply(update)
    } catch (error) {
      if (this.ended) return
      const unreachable = !(error instanceof ApiError) || error.kind === 'unreachable'
      const slow = error instanceof ApiError && error.kind === 'timeout'
      this.emit({
        status: this.state.status === 'rerouting' ? 'checking' : this.state.status,
        connected: !unreachable && this.session !== null,
        note: unreachable
          ? 'Offline: guiding on this device; rerouting resumes when the server answers.'
          : slow
            ? 'The routing server did not answer in time; still guiding on the last route.'
            : 'Could not plan a new route from here; still guiding on the last one.',
      })
    } finally {
      this.inFlight = false
    }
  }

  private send(fix: Fix): Promise<NavigationUpdate> {
    return this.options.api.location(this.session!, {
      lat: fix.lat,
      lon: fix.lon,
      timestamp: new Date(fix.timestamp).toISOString(),
      accuracy_m: fix.accuracyM,
      heading_deg: fix.headingDeg === null ? null : ((fix.headingDeg % 360) + 360) % 360,
      speed_mps: fix.speedMps,
    })
  }

  private apply(update: NavigationUpdate) {
    if (this.ended) return
    if (update.rerouted && update.remaining_route) {
      const route = this.options.routeOf(update.remaining_route)
      if (route) {
        this.along = cumulative(route.line)
        const fix = this.state.fix
        this.emit({
          route,
          status: 'on_route',
          connected: true,
          reroutes: this.state.reroutes + 1,
          progress: fix ? progressOn(route, [fix.lat, fix.lon], fix.accuracyM, this.along) : null,
          note: update.reason === 'off_route' ? 'You left the route: here is a new one from where you are.' : null,
        })
        return
      }
    }
    const failed = update.reason.startsWith('replan_failed')
    const status: NavStatus =
      update.reason === 'off_route_unconfirmed' || update.reason === 'off_route_retry_pending' || failed
        ? 'checking'
        : update.reason === 'poor_accuracy'
          ? 'weak_signal'
          : update.reason === 'replan_in_progress'
            ? 'rerouting'
            : 'on_route'
    this.emit({
      status,
      connected: true,
      note: failed ? 'Could not plan a new route from here; still guiding on the last one.' : status === 'on_route' ? null : this.state.note,
    })
  }
}
