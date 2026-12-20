import { useEffect, useState } from 'react'
import type { ApiErrorKind } from '../api/errors'
import { coverageText, forecastProblemText, tripTitle } from '../lib/describe'
import { clockOf } from '../lib/time'
import { TIME_BUDGET_S, useJourney } from '../state/journeyContext'
import { Icon } from './Icon'
import './status.css'

const ERRORS: Record<ApiErrorKind, { title: string; help: string }> = {
  unreachable: { title: 'Can’t reach the routing server', help: 'Check your connection and that the FogRoute server is running, then try again.' },
  timeout: { title: 'The search took too long', help: 'Long trips take the most work. Try again, or allow a shorter detour.' },
  // Worded per trip by coverageText; these are only fallbacks.
  outside_india: { title: 'That place is outside India', help: 'FogRoute plans drives within India. Choose a start and destination in India.' },
  outside_coverage: { title: 'That trip is outside the road map', help: 'This server has no road map for one of those places yet.' },
  too_large: { title: 'That trip is too long to plan', help: 'Split it into shorter legs and plan each one.' },
  roads_unavailable: { title: 'Road data is offline', help: 'The server is running but can’t read its road map. Try again in a few minutes.' },
  no_forecast_model: { title: 'No fog forecast on this server', help: 'Routes can’t be compared without one. Ask whoever runs the server to turn a fog model on.' },
  invalid: { title: 'The server didn’t accept this trip', help: 'Check the places and times, then try again.' },
  server: { title: 'The routing server had a problem', help: 'Your trip is still here. Try again in a moment.' },
  not_found: { title: 'The routing server lost this trip', help: 'Your trip is still here. Try again in a moment.' },
}

const EMPTY: Record<string, { title: string; help: string }> = {
  no_route: { title: 'No route fits these limits', help: 'Allow a longer detour, or move the start or destination closer to a main road.' },
  no_road_connection: { title: 'No road connects these places', help: 'They are on separate road networks, such as an island and the mainland. Choose places that a road joins.' },
  timeout: { title: 'No route found in time', help: 'The search stopped before finding any route. Try again, or allow a shorter detour.' },
  origin_snap_failed: { title: 'No road near your start', help: 'Choose a starting point closer to a road.' },
  destination_snap_failed: { title: 'No road near your destination', help: 'Choose a destination closer to a road.' },
}

function Loading() {
  const { pending, trip, cancel } = useJourney()
  const [elapsed, setElapsed] = useState(0)
  const startedAt = pending?.startedAt
  useEffect(() => {
    if (startedAt === undefined) return
    const timer = window.setInterval(() => setElapsed((Date.now() - startedAt) / 1000), 500)
    return () => window.clearInterval(timer)
  }, [startedAt])
  const late = elapsed > TIME_BUDGET_S
  return (
    <div className="status">
      <div role="status">
        <h2>Comparing routes</h2>
        <p>{tripTitle(trip)}. Scoring each road for time and for the fog predicted when you would reach it.</p>
      </div>
      {/* The server reports no progress, so this shows time used, not work done. */}
      <div className="status-progress" aria-hidden="true">
        <i style={{ scale: `${Math.min(1, elapsed / TIME_BUDGET_S)} 1` }} />
      </div>
      <div className="status-actions">
        <span className="status-elapsed">
          {late ? 'Finishing up' : `${Math.floor(elapsed)} s of up to ${TIME_BUDGET_S} s`}
        </span>
        <button type="button" className="second-button" onClick={cancel}>
          Cancel
        </button>
      </div>
    </div>
  )
}

/** Everything that is not a result: loading, failures and searches that found nothing. */
export function Status() {
  const { phase, error, response, search, go, trip } = useJourney()
  if (phase === 'loading') return <Loading />
  if (phase !== 'error' && phase !== 'empty') return null
  const text =
    phase === 'error'
      ? error && (error.kind === 'outside_india' || error.kind === 'outside_coverage')
        ? coverageText(error, trip)
        : ERRORS[error?.kind ?? 'server']
      : (EMPTY[response?.status ?? ''] ?? { title: 'No route found', help: 'Change the trip and try again.' })
  return (
    <div className="status" role="alert">
      <Icon name="alert" className="status-icon" />
      <h2>{text.title}</h2>
      <p>{text.help}</p>
      <div className="status-actions">
        <button type="button" className="main-button" onClick={search}>
          Try again
        </button>
        <button type="button" className="second-button" onClick={() => go('plan')}>
          Edit trip
        </button>
      </div>
    </div>
  )
}

/** Says where the fog data comes from, and what it can't tell you. Always on screen with a result. */
export function DataNotice() {
  const { view, selected } = useJourney()
  if (!view) return null
  const gap = selected?.forecast
  const why = gap === 'none' || gap === 'partial' || view.forecast?.stale ? forecastProblemText(view) : null
  return (
    <div className="data-notice">
      {view.forecast?.stale && (
        <p className="data-gap">
          <Icon name="alert" /> The latest forecast couldn’t be loaded. The fog shown is from an older one{view.forecast.retrieved_at && `, loaded at ${clockOf(view.forecast.retrieved_at)}`}, so no route is recommended.
        </p>
      )}
      {gap === 'none' && (
        <p className="data-gap">
          <Icon name="alert" /> There is no fog forecast for this trip, so routes are compared on time and distance only.
        </p>
      )}
      {gap === 'partial' && (
        <p className="data-gap">
          <Icon name="alert" /> The forecast covers only part of this trip. Striped sections are unknown, not clear.
        </p>
      )}
      {why && <p>{why}</p>}
      <details>
        <summary>
          <span>
            <b>{view.synthetic ? 'Synthetic fog, not a forecast' : 'A prediction, not a guarantee'}</b>
            <small>What this can and can’t tell you</small>
          </span>
          <Icon name="down" />
        </summary>
        <p>{view.disclaimer}</p>
        <ul>
          {view.notes.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
        <p>
          Roads: OpenStreetMap contributors. Map tiles: OpenFreeMap. Place search: Photon.
          {view.forecast?.provider === 'open-meteo' && (
            <>
              {' '}
              Weather data by <a href="https://open-meteo.com/">Open-Meteo.com</a> (<a href="https://creativecommons.org/licenses/by/4.0/">CC BY 4.0</a>),
              turned into a fog score by FogRoute.
            </>
          )}
        </p>
      </details>
    </div>
  )
}
