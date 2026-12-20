import { adviceText, exposureShort, fogLengthText, peakExposure, forecastText, reasonText, score, versus, visibilityText, whereText } from '../lib/describe'
import { isFog, LEVEL_LABEL, type RouteView } from '../lib/journey'
import { clockOf, clockSince, distance, duration, plusSeconds } from '../lib/time'
import { useMedia, WIDE } from '../lib/useMedia'
import { detourFor, useJourney } from '../state/journeyContext'
import { DepartureChart } from './DepartureChart'
import { LevelMark } from './FogStrip'
import './results.css'

// The pieces the results are built from.

/** Exposure as a bar on a scale shared by every route shown. */
function ExposureBar({ route, peak, outdated }: { route: RouteView; peak: number; outdated: boolean }) {
  // An outdated forecast is no measure to compare routes by.
  const value = outdated ? null : route.api.exposure.value
  return (
    <span className="exposure-bar" data-unknown={value === null} aria-hidden="true">
      <i style={{ width: value === null ? '100%' : `${Math.max(value > 0 ? 2 : 0, (value / peak) * 100)}%` }} />
    </span>
  )
}

/** Every route with what it costs and gains, as one choice. */
export function RouteList() {
  const { view, selectedId, select } = useJourney()
  if (!view) return null
  const peak = peakExposure(view)
  return (
    <div className="routes" role="radiogroup" aria-label="Routes">
      {view.routes.map((route) => {
        const other = versus(route, view)
        return (
          <label key={route.id} className="route">
            <input type="radio" name="route" checked={route.id === selectedId} onChange={() => select(route.id)} />
            <span className="route-main">
              <b>{route.title}</b>
              <small>
                {route.name}, {distance(route.api.length_m)}
                {other && ` (${other.road})`}
              </small>
            </span>
            <span className="route-time">
              <b>{duration(route.api.drive_s)}</b>
              <small>{other ? `${other.time}, arrive ${clockSince(route.api.departure, route.api.arrival)}` : `Arrive ${clockSince(route.api.departure, route.api.arrival)}`}</small>
            </span>
            <span className="route-fog">
              <ExposureBar route={route} peak={peak} outdated={view.outdated} />
              <small>{other?.fog ?? exposureShort(route, view)}</small>
            </span>
          </label>
        )
      })}
    </div>
  )
}

/** Why there are no more routes to compare, and the one thing that would change it. */
export function MoreRoutes() {
  const { view, trip, replan } = useJourney()
  const choices = view?.choices
  if (!choices?.reason || !choices.message) return null
  const wider = choices.reason === 'detour_limit' && choices.next_extra_s !== null ? detourFor(choices.next_extra_s) : null
  return (
    <div className="more-routes">
      <p className="quiet">{choices.message}</p>
      {wider !== null && wider > trip.detourMinutes && (
        <button type="button" className="second-button" onClick={() => replan({ detourMinutes: wider })}>
          Allow up to {duration(wider * 60)} extra
        </button>
      )}
    </div>
  )
}

export function DepartureSection() {
  const { view, go } = useJourney()
  if (!view) return null
  if (!view.advice) {
    return (
      <section className="block">
        <h2>When to leave</h2>
        <p className="quiet">
          {view.departuresUnknown && view.outdated
            ? 'Departure times aren’t compared: the forecast is out of date. The routes leave at the earliest one.'
            : view.departuresUnknown
            ? 'Departure times can’t be compared: there is no forecast for this trip at the times you gave. The routes leave at the earliest one.'
            : 'This trip has one departure time. Give a range of times to see whether waiting lowers the predicted fog.'}
        </p>
        <button type="button" className="second-button" onClick={() => go('plan')}>
          Change departure
        </button>
      </section>
    )
  }
  const advice = adviceText(view.advice, view)
  return (
    <section className="block">
      <h2>{advice.title}</h2>
      <p className="quiet">{advice.detail}</p>
      <DepartureChart advice={view.advice} />
    </section>
  )
}

/** The parts of the drive where fog is predicted, at the time they are driven. */
export function FogSections() {
  const { shown: route, clock, setSnap } = useJourney()
  const wide = useMedia(WIDE)
  if (!route) return null
  const foggy = route.stretches.filter((x) => isFog(x.level) || x.level === 'unknown')
  if (foggy.length === 0) return <p className="quiet">No fog is predicted along this route at the times you would drive it. Conditions can still change.</p>
  return (
    <ul className="sections">
      {foggy.map((x) => (
        <li key={x.startS}>
          <button
            type="button"
            onClick={() => {
              clock.set(Date.parse(route.api.departure) + ((x.startS + x.endS) / 2) * 1000)
              if (!wide) setSnap('peek')
            }}
          >
            <time>{clockOf(plusSeconds(route.api.departure, x.startS))}</time>
            <span>
              <LevelMark level={x.level} />
              <small>{whereText(x)}</small>
              {visibilityText(x.visibilityM) && <small>{visibilityText(x.visibilityM)}</small>}
            </span>
            <span className="sections-length">{distance(x.endM - x.startM)}</span>
          </button>
        </li>
      ))}
    </ul>
  )
}

/** The server's reasons for its first choice; they are about that route, whichever is selected. */
export function WhyThisRoute() {
  const { view, trip } = useJourney()
  if (!view) return null
  const { recommendation } = view
  return (
    <section className="block">
      <h2>{view.recommendedId ? 'Why this route?' : 'Why no recommendation?'}</h2>
      {recommendation ? (
        <ul className="reasons">
          {recommendation.reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      ) : null}
      {view.recommendedId && <p className="quiet">{reasonText(view, trip)}</p>}
      {recommendation && recommendation.cautions.length > 0 && (
        <ul className="reasons quiet">
          {recommendation.cautions.map((caution) => (
            <li key={caution}>{caution}</li>
          ))}
        </ul>
      )}
    </section>
  )
}

export function RouteDetails() {
  const { shown: route, view, go } = useJourney()
  if (!route || !view) return null
  const rows: [string, string][] = [
    ['Leave', clockOf(route.api.departure)],
    ['Arrive', clockSince(route.api.departure, route.api.arrival)],
    ['Driving', duration(route.api.drive_s)],
    ['Distance', distance(route.api.length_m)],
    ['Road with fog predicted', fogLengthText(route)],
    view.timeUnits
      ? ['Fog risk', route.api.exposure.value === null ? 'unknown' : `${duration(route.api.exposure.value)} (fog-risk time)`]
      : ['Exposure score', score(route.api.exposure.value)],
    ...(route.api.fog_summary
      ? ([
          ['Under 1 km visibility', duration(route.api.fog_summary.low_visibility_s)],
          ['Worst predicted', route.api.fog_summary.worst_band === 'unknown' ? 'No forecast' : LEVEL_LABEL[route.api.fog_summary.worst_band]],
        ] as [string, string][])
      : []),
  ]
  const source = forecastText(view)
  return (
    <section className="block">
      <h2>Route details</h2>
      <dl className="facts">
        {rows.map(([name, value]) => (
          <div key={name}>
            <dt>{name}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      {source && <p className="quiet">{source}.</p>}
      <button type="button" className="second-button" onClick={() => go('plan')}>
        Change preferences
      </button>
    </section>
  )
}
