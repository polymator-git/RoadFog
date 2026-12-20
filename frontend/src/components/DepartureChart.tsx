import { useState } from 'react'
import { exposureChange, score, changeAgainst } from '../lib/describe'
import type { DepartureAdvice } from '../lib/journey'
import { clockOf, duration } from '../lib/time'
import { useJourney } from '../state/journeyContext'
import './departures.css'

/** One column per departure examined; height is the best trip's fog exposure score. */
export function DepartureChart({ advice }: { advice: DepartureAdvice }) {
  const { view, selected, viewDeparture } = useJourney()
  const shown = selected?.api.departure ?? null
  const [picked, setPicked] = useState<string | null>(null)
  const active = picked ?? shown
  const option = advice.options.find((o) => o.departure === active) ?? advice.best
  const peak = Math.max(...advice.options.map((o) => o.exposure ?? 0), 1)
  if (!view) return null
  const change = option.departure === advice.earliest.departure ? null : exposureChange(option.exposure, advice.earliest.exposure, view)

  return (
    <div className="departures">
      <div className="departures-plot" role="group" aria-label="Fog exposure score by departure time">
        {advice.options.map((o) => (
          <button
            key={o.departure}
            type="button"
            aria-pressed={o.departure === option.departure}
            aria-label={`Leave ${clockOf(o.departure)}, arrive ${o.arrival ? clockOf(o.arrival) : 'unknown'}, exposure score ${score(o.exposure)}${o.departure === advice.best.departure ? ', recommended' : ''}`}
            onClick={() => setPicked(o.departure)}
          >
            <span className="departures-track">
              <span className="departures-score">{score(o.exposure)}</span>
              <span
                className="departures-bar"
                data-best={o.departure === advice.best.departure}
                data-unknown={o.exposure === null}
                style={{ height: o.exposure === null ? '70%' : `${(o.exposure / peak) * 76}%` }}
              />
            </span>
            <span className="departures-time">{clockOf(o.departure)}</span>
          </button>
        ))}
      </div>
      <div className="departures-detail" aria-live="polite">
        <p>
          <b>
            {clockOf(option.departure)} to {option.arrival ? clockOf(option.arrival) : 'unknown'}
          </b>
          {option.departure === advice.best.departure && ' (recommended)'}
          <span>
            {option.drive_s !== null && `${duration(option.drive_s)} driving. `}
            {change ? `${changeAgainst(change, `leaving at ${clockOf(advice.earliest.departure)}`)}.` : `Exposure score ${score(option.exposure)}, lower is less fog.`}
          </span>
        </p>
        {option.departure !== shown && (
          <button
            type="button"
            className="second-button"
            onClick={() => {
              setPicked(null)
              viewDeparture(option.departure)
            }}
          >
            Show routes at {clockOf(option.departure)}
          </button>
        )}
      </div>
    </div>
  )
}
