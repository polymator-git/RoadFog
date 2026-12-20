import type { NavStatus } from '../lib/navController'
import { clockOf, distance, duration, regionIso } from '../lib/time'
import { LEVEL_LABEL } from '../lib/visibility'
import { useJourney } from '../state/journeyContext'
import { useNavigation } from '../state/navigationContext'
import { Icon } from './Icon'
import './navigate.css'

const STATUS: Record<NavStatus, string> = {
  starting: 'Finding your position…',
  on_route: 'On route',
  checking: 'Off the route? Checking…',
  rerouting: 'Finding a new route…',
  weak_signal: 'Weak GPS signal',
  arrived: 'You have arrived',
  denied: 'Location permission refused',
  no_location: 'Location not available',
  stopped: 'Navigation stopped',
}

const SPEEDUPS = [1, 10, 20, 60] as const

/** Live guidance: where you are on the route and what is left of it. No voice or turn instructions. */
export function Navigate() {
  const { back } = useJourney()
  const { state, mode, stop, leaveRoute, speedup, setSpeedup } = useNavigation()
  if (!state) return null
  const { status, progress, fix, note, simulated, connected, reroutes } = state
  const ended = status === 'arrived' || status === 'stopped' || status === 'denied' || status === 'no_location'
  const band = progress?.band && progress.band !== 'unknown' ? progress.band : null
  const away = status === 'checking' || status === 'rerouting'

  return (
    <section className="navigate" aria-label="Navigation">
      <p className="navigate-mode" data-simulated={simulated}>
        {simulated ? (
          <>
            <b>SIMULATED POSITION</b> — a demonstration drive along the route, not your location
          </>
        ) : (
          <>
            <Icon name="locate" /> Live GPS{fix?.accuracyM != null && <span> · ±{Math.round(fix.accuracyM)} m</span>}
          </>
        )}
      </p>

      <p className="navigate-status" data-status={status} role="status" aria-live="polite">
        {STATUS[status]}
        {reroutes > 0 && !ended && <span> · rerouted {reroutes === 1 ? 'once' : `${reroutes} times`}</span>}
      </p>

      {progress && !ended && (
        <>
          <div className="navigate-left">
            <span>
              <b>{duration(progress.remainingS)}</b> · {distance(progress.remainingM)}
            </span>
            {!simulated && fix && <span>Arrive about {clockOf(regionIso(fix.timestamp + progress.remainingS * 1000))}</span>}
          </div>
          <dl className="navigate-roads">
            {/* Off the line, the nearest point of the route says little about the roads ahead. */}
            {!away && progress.road && (
              <div>
                <dt>Now on</dt>
                <dd>{progress.road}</dd>
              </div>
            )}
            {!away && progress.next && (
              <div>
                <dt>Then</dt>
                <dd>
                  {progress.next.name} in {distance(progress.next.inM)}
                </dd>
              </div>
            )}
            {band && (
              <div>
                <dt>Forecast here</dt>
                <dd data-level={band}>{LEVEL_LABEL[band]}</dd>
              </div>
            )}
          </dl>
          <p className="navigate-basis">Times use the plan’s speeds, slowed where fog is forecast; there is no live traffic.</p>
        </>
      )}

      {note && <p className="navigate-note">{note}</p>}
      {!connected && !ended && !note && <p className="navigate-note">Connecting to the routing server…</p>}

      <div className="navigate-actions">
        {ended ? (
          <button type="button" className="main-button" onClick={back}>
            <Icon name="back" /> Back to routes
          </button>
        ) : (
          <button type="button" className="main-button navigate-stop" onClick={stop}>
            <Icon name="close" /> Stop
          </button>
        )}
        {mode === 'simulated' && !ended && leaveRoute && (
          <button type="button" className="second-button" onClick={leaveRoute}>
            Leave the route (demo)
          </button>
        )}
      </div>

      {mode === 'simulated' && !ended && setSpeedup && (
        <fieldset className="navigate-speed">
          <legend>Simulated speed</legend>
          {SPEEDUPS.map((s) => (
            <label key={s}>
              <input type="radio" name="speedup" checked={speedup === s} onChange={() => setSpeedup(s)} />
              {s}×
            </label>
          ))}
        </fieldset>
      )}
    </section>
  )
}
