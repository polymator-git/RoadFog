import type { ForecastInfo } from '../api/types'
import { momentAt, type Moment } from './fogField'
import type { DepartureAdvice, FogLevel, RouteView } from './journey'

// What the forecast player plays: one trip, from the departure to the arrival
// of the route on screen. Which departures can be compared is a separate
// question, and never makes the playback longer.

export interface Span {
  /** Milliseconds since the epoch. */
  from: number
  to: number
}

export function tripSpan({ api }: RouteView): Span {
  const from = Date.parse(api.departure)
  return { from, to: Math.max(from, Date.parse(api.arrival)) }
}

/** First and last departure that can be tried on the same road. */
export function departureSpan(selected: RouteView, advice: DepartureAdvice | null, earliest: number, fixedSteps: number, stepMs: number): Span {
  const planned = Date.parse(selected.api.departure)
  const options = advice?.options
  return options
    ? { from: Date.parse(options[0].departure), to: Date.parse(options[options.length - 1].departure) }
    : { from: Math.min(planned, earliest), to: planned + fixedSteps * stepMs }
}

export const clampTo = ({ from, to }: Span, time: number) => Math.min(to, Math.max(from, time))

/** The moment after which the forecast says nothing, or null when it has no end. */
export function forecastEnd(forecast: ForecastInfo | null | undefined): number | null {
  const end = forecast ? Date.parse(forecast.valid_to) : NaN
  return Number.isNaN(end) ? null : end
}

export interface Condition {
  moment: Moment | null
  level: FogLevel
  /** The forecast ended before this moment, so nothing is known about it. */
  expired: boolean
}

/** Where the vehicle is at `time`, and what is known about the fog there and then. */
export function conditionAt(route: RouteView, forecast: ForecastInfo | null | undefined, time: number): Condition {
  const moment = momentAt(route, (time - Date.parse(route.api.departure)) / 1000)
  const end = forecastEnd(forecast)
  const expired = end !== null && time > end
  return { moment, level: expired || !moment ? 'unknown' : moment.stretch.level, expired }
}
