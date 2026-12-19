import { useEffect } from 'react'
import { changeAgainst, exposureChange, score } from '../lib/describe'
import { momentAt } from '../lib/fogField'
import { LEVEL_LABEL, type RouteView } from '../lib/journey'
import { nearestPlace } from '../lib/places'
import { clockOf, distance, plusSeconds, regionIso } from '../lib/time'
import { toRequestWindow, useForecastTime, useJourney } from '../state/journeyContext'
import { Icon } from './Icon'
import { TimeDistance } from './TimeDistance'
import './player.css'

const STEP_MS = 30 * 60_000
const FIXED_TRIP_STEPS = 6

/** Forecast time and vehicle position side by side, because they are two different things. */
function Readout({ route }: { route: RouteView }) {
  const { time } = useForecastTime()
  const at = time ?? Date.parse(route.api.departure)
  const seconds = (at - Date.parse(route.api.departure)) / 1000
  const moment = momentAt(route, seconds)
  const near = moment && nearestPlace({ lat: moment.point[0], lon: moment.point[1] }, 25_000)
  const { level } = moment?.stretch ?? { level: 'unknown' as const }
  return (
    <dl className="player-readout">
      <div>
        <dt>Forecast for</dt>
        <dd>{clockOf(regionIso(at))}</dd>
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
              Arrived <small>Expected at {clockOf(route.api.arrival)}</small>
            </>
          ) : (
            moment && (
              <>
                {near ? `Near ${near.name}` : 'On the way'}
                <small>
                  <i data-level={level} />
                  {distance(moment.metres)} in, {level === 'none' ? 'no fog predicted' : level === 'unknown' ? 'no forecast here' : `${LEVEL_LABEL[level].toLowerCase()} fog predicted`}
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
  const { view, selected, shown, field, trip, clock, setTryDeparture, viewDeparture, phase } = useJourney()
  const ready = selected !== null
  const planned = selected ? Date.parse(selected.api.departure) : 0
  const options = view?.advice?.options
  const first = options ? Date.parse(options[0].departure) : Math.min(planned, Date.parse(toRequestWindow(trip)[0]))
  const last = options ? Date.parse(options[options.length - 1].departure) : planned + (field ? FIXED_TRIP_STEPS * STEP_MS : 0)
  const to = last + (selected?.api.drive_s ?? 0) * 1000

  // Opening the player is asking to play.
  useEffect(() => {
    if (!ready) return
    if (clock.read().time === null) clock.set(planned)
    clock.play(first, to)
    return clock.pause
    // Only on opening: changing the departure must not restart it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ready, clock])

  if (!view || !selected || !shown) return null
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
        <PlayButton from={first} to={to} start={planned} />
        <Readout route={shown} />
      </div>
      <TimeDistance route={shown} field={field} from={first} to={to} startName={trip.origin?.name ?? 'Start'} endName={trip.destination?.name ?? 'End'} />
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
          This forecast gives fog along your route at the time you reach each place, not as a map that changes over time. Playback shows the vehicle only.
        </p>
      )}
      {view.synthetic && <p className="player-note">Synthetic fog made up for this demonstration, not a forecast.</p>}
    </div>
  )
}
