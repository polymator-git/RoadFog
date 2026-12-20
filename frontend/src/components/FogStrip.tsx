import type { CSSProperties } from 'react'
import { LEVEL_HEIGHT, LEVEL_LABEL, type FogLevel, type RouteView } from '../lib/journey'
import { momentAt } from '../lib/fogField'
import { clockOf, plusSeconds } from '../lib/time'
import { useForecastTime, useJourney } from '../state/journeyContext'
import { Scrubber } from './Scrubber'
import './fog.css'

/** The level's colour and height with its name. */
export function LevelMark({ level }: { level: FogLevel }) {
  return (
    <span className="level-mark">
      <span className="level-swatch" data-level={level} style={{ '--h': LEVEL_HEIGHT[level] } as CSSProperties} />
      {LEVEL_LABEL[level]}
    </span>
  )
}

interface PlotProps {
  route: RouteView
  /** Shared clock axis in seconds after `offsetS`; defaults to the route's own drive. */
  axisS?: number
  offsetS?: number
}

/** Predicted fog against time on the road. Taller and deeper colour is denser fog. */
export function FogPlot({ route, axisS = route.api.drive_s, offsetS = 0 }: PlotProps) {
  return (
    <div className="strip-plot">
      {route.stretches.map((x) => (
        <span
          key={x.startS}
          className="strip-run"
          data-level={x.level}
          style={{
            left: `${((x.startS + offsetS) / axisS) * 100}%`,
            width: `${((x.endS - x.startS) / axisS) * 100}%`,
            height: `${LEVEL_HEIGHT[x.level] * 100}%`,
          }}
        />
      ))}
    </div>
  )
}

/** The plot as a slider that moves the vehicle along the route. */
export function FogStrip({ route }: { route: RouteView }) {
  const { clock } = useJourney()
  const { time } = useForecastTime()
  const start = Date.parse(route.api.departure)
  const seconds = time === null ? null : Math.min(route.api.drive_s, Math.max(0, (time - start) / 1000))
  const moment = momentAt(route, seconds ?? 0)
  return (
    <div>
      <Scrubber
        className="strip"
        min={0}
        max={Math.round(route.api.drive_s)}
        step={300}
        value={Math.round(seconds ?? 0)}
        onChange={(s) => clock.set(start + s * 1000)}
        label="Position along the journey"
        valueText={moment ? `${clockOf(moment.clock)}, ${LEVEL_LABEL[moment.stretch.level]} predicted fog` : ''}
      >
        <FogPlot route={route} />
        {seconds !== null && <span className="strip-focus" style={{ left: `${(seconds / route.api.drive_s) * 100}%` }} />}
      </Scrubber>
      <div className="strip-times" aria-hidden="true">
        {[0, 0.5, 1].map((share) => (
          <span key={share}>{clockOf(plusSeconds(route.api.departure, route.api.drive_s * share))}</span>
        ))}
      </div>
    </div>
  )
}
