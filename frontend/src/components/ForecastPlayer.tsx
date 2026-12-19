import { useEffect, useMemo } from 'react'
import { changeAgainst, exposureChange, score } from '../lib/describe'
import { LEVEL_LABEL, type RouteView } from '../lib/journey'
import { nearestPlace } from '../lib/places'
import { conditionAt, departureSpan, forecastEnd, tripSpan } from '../lib/playback'
import { clockOf, clockSince, distance, plusSeconds, regionIso } from '../lib/time'
import { toRequestWindow, useForecastTime, useJourney } from '../state/journeyContext'
import { Icon } from './Icon'
import { TimeDistance } from './TimeDistance'
import './player.css'

const STEP_MS = 30 * 60_000
const FIXED_TRIP_STEPS = 6

/** Forecast time and vehicle position side by side, because they are two different things. */
function Readout({ route }: { route: RouteView }) {
  const { view } = useJourney()
  const { time } = useForecastTime()
  const at = time ?? Date.parse(route.api.departure)
  const seconds = (at - Date.parse(route.api.departure)) / 1000
  const { moment, level, expired } = conditionAt(route, view?.forecast, at)
  const near = moment && nearestPlace({ lat: moment.point[0], lon: moment.point[1] }, 25_000)
  const known = level === 'none' ? 'no fog predicted' : level === 'unknown' ? 'no forecast here' : `${LEVEL_LABEL[level].toLowerCase()} fog predicted`
  return (
    <dl className="player-readout">
      <div>
        <dt>Forecast for</dt>
        <dd>{clockSince(route.api.departure, regionIso(at))}</dd>
      </div>
      <div>
        <dt>Your vehicle</dt>
        <dd>
          {seconds < 0 ? (
            <>
              Not left yet <small>Leaves at {clockOf(route.api.departure)}</small>
            </>
          ) : seconds >= route.api.drive_s ? (
            <>
              Arrived <small>Expected at {clockSince(route.api.departure, route.api.arrival)}</small>
            </>
          ) : (
            moment && (
              <>
                {near ? `Near ${near.name}` : 'On the way'}
                <small>
                  <i data-level={level} />
                  {distance(moment.metres)} in, {expired ? 'forecast unavailable' : known}
                </small>
              </>
            )
          )}
        </dd>
      </div>
    </dl>
  )
}

function PlayButton({ from, to, start }: { from: number; to: number; start: number }) {
  const { clock } = useJourney()
  const { playing } = useForecastTime()
  return (
    <button
      type="button"
      className="player-play"
      aria-label={playing ? 'Pause' : 'Play the forecast'}
      onClick={() => {
        if (playing) return clock.pause()
        if (clock.read().time === null) clock.set(start)
        clock.play(from, to)
      }}
    >
      <Icon name={playing ? 'pause' : 'play'} />
    </button>
  )
}

interface Props {
  onClose: () => void
}

export function ForecastPlayer({ onClose }: Props) {
  const { view, selected, shown, field, weather, trip, clock, setTryDeparture, viewDeparture, phase } = useJourney()
  const ready = shown !== null
  const planned = selected ? Date.parse(selected.api.departure) : 0
  // Playback covers the trip on screen. Departures to compare are the stepper's business.
  const trial = selected && departureSpan(selected, view?.advice ?? null, Date.parse(toRequestWindow(trip)[0]), field ? FIXED_TRIP_STEPS : 0, STEP_MS)
  const span = useMemo(() => (shown ? tripSpan(shown) : null), [shown])

  // Another route or departure moves the ends, and the playhead with them.
  useEffect(() => {
    if (span) clock.setRange(span)
  }, [clock, span])

  // Opening the player is asking to play.
  useEffect(() => {
    if (!ready || !span) return
    if (clock.read().time === null) clock.set(span.from)
    clock.play(span.from, span.to)
    return clock.pause
    // Only on opening: changing the route or departure must not restart it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, clock])

  if (!view || !selected || !shown || !span || !trial) return null
  const { from: first, to: last } = trial
  const ends = forecastEnd(view.forecast)
  const departure = Date.parse(shown.api.departure)
  const trying = departure !== planned
  const change = trying ? exposureChange(shown.api.exposure.value, selected.api.exposure.value, view) : null
  const move = (by: number) => {
    const next = Math.min(last, Math.max(first, departure + by * STEP_MS))
    setTryDeparture(next === planned ? null : plusSeconds(selected.api.departure, (next - planned) / 1000))
  }

  return (
    <div className="player">
      <header className="player-head">
        <h2>Forecast playback</h2>
        <button type="button" className="icon-button" aria-label="Close playback" onClick={onClose}>
          <Icon name="close" />
        </button>
      </header>
      <div className="player-top">
        <PlayButton from={span.from} to={span.to} start={span.from} />
        <Readout route={shown} />
      </div>
      <TimeDistance route={shown} field={field} from={span.from} to={span.to} startName={trip.origin?.name ?? 'Start'} endName={trip.destination?.name ?? 'End'} />
      {field ? (
        <div className="player-leave">
          <div className="player-stepper" role="group" aria-label="Departure time">
            <button type="button" aria-label="Leave 30 minutes earlier" disabled={departure <= first} onClick={() => move(-1)}>
              <Icon name="minus" />
            </button>
            <span aria-live="polite">
              <small>Leave at</small>
              <b>{clockOf(shown.api.departure)}</b>
            </span>
            <button type="button" aria-label="Leave 30 minutes later" disabled={departure >= last} onClick={() => move(1)}>
              <Icon name="plus" />
            </button>
          </div>
          <p>
            <b>Exposure {score(shown.api.exposure.value)}</b>
            <span>
              {trying
                ? change
                  ? changeAgainst(change, `leaving at ${clockOf(selected.api.departure)}`)
                  : `Much the same as leaving at ${clockOf(selected.api.departure)}`
                : 'Lower is less fog'}
            </span>
          </p>
          {trying && (
            <button type="button" className="second-button" disabled={phase === 'loading'} onClick={() => viewDeparture(shown.api.departure)}>
              Find routes for {clockOf(shown.api.departure)}
            </button>
          )}
        </div>
      ) : (
        <p className="player-note">
          {weather.field?.has.fog
            ? 'The map follows the area forecast hour by hour. The colours on your route are the fog at the time you reach each place.'
            : 'This forecast gives fog along your route at the time you reach each place, not as a map that changes over time. Playback shows the vehicle only.'}
        </p>
      )}
      {ends !== null && ends < span.to && (
        <p className="player-note">
          The forecast ends at {clockOf(regionIso(ends))}, before you arrive. Conditions after that are unavailable, not clear.
        </p>
      )}
      {view.synthetic && <p className="player-note">Synthetic fog made up for this demonstration, not a forecast.</p>}
    </div>
  )
}
