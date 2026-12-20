import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ForecastInfo, OptimizeResponse } from '../src/api/types'
import { readField, replayRoute } from '../src/lib/fogField'
import { ForecastClock } from '../src/lib/forecastClock'
import { buildJourney } from '../src/lib/journey'
import { conditionAt, departureSpan, tripSpan } from '../src/lib/playback'
import { clockOf, plusSeconds, regionIso } from '../src/lib/time'
import { RECORDED, SAMPLE_FOG } from './sample'

const HALF_HOUR = 30 * 60_000
const at = (time: string) => Date.parse(`2026-12-20T${time}:00+05:30`)

/** A recorded answer moved to another departure, with the drive stretched to end at `arrival`. */
function tripAt(departure: string, arrival: string): OptimizeResponse {
  const response = structuredClone(RECORDED['0600'])
  for (const route of response.routes) {
    const scale = (at(arrival) - at(departure)) / 1000 / route.drive_s
    route.departure = `2026-12-20T${departure}:00+05:30`
    route.arrival = `2026-12-20T${arrival}:00+05:30`
    route.drive_s *= scale
    let s = 0
    for (const segment of route.segments!) {
      segment.duration_s *= scale
      segment.exposure = segment.exposure === null ? null : segment.exposure * scale
      segment.entry = plusSeconds(route.departure, s)
      s += segment.duration_s
      segment.exit = plusSeconds(route.departure, s)
    }
  }
  return response
}

/** Departures every 30 minutes over a 3 h window from 14:00. */
function withWindow(response: OptimizeResponse): OptimizeResponse {
  const options = Array.from({ length: 7 }, (_, i) => ({
    departure: regionIso(at('14:00') + i * HALF_HOUR), arrival: regionIso(at('18:19') + i * HALF_HOUR),
    wait_s: i * 1800, status: 'screened', drive_s: 15_540, exposure: 900, length_m: 250_000, objective: 2, approximate: false,
  }))
  return { ...response, departure_optimisation: { best: options[0], leave_now: options[0], options } }
}

const forecast = (valid_to: string): ForecastInfo => ({
  provider: 'open-meteo', weather_model: 'best_match', retrieved_at: '2026-12-20T13:50:00+05:30', age_s: 60,
  stale: false, missing_share: 0, valid_from: '2026-12-20T05:30:00+05:30', valid_to,
})

describe('what playback covers', () => {
  const view = buildJourney(withWindow(tripAt('14:00', '18:19')), null)

  it('stops a 14:00 to 18:19 trip at 18:19, whatever the departure window', () => {
    for (const route of view.routes) {
      const { from, to } = tripSpan(route)
      expect([clockOf(regionIso(from)), clockOf(regionIso(to))]).toEqual(['14:00', '18:19'])
    }
  })

  it('tells a window nothing could be said about from a single departure', () => {
    const trip = tripAt('14:00', '18:19')
    const unknown = { ...trip, departure_optimisation: { status: 'no_forecast', best: null, leave_now: null, options: [] } }
    expect(buildJourney(unknown, null)).toMatchObject({ advice: null, departuresUnknown: true })
    expect(buildJourney(trip, null).departuresUnknown).toBe(false)
  })

  it('keeps the departures to compare apart from that', () => {
    const span = departureSpan(view.routes[0], view.advice, at('14:00'), 0, HALF_HOUR)
    expect([span.from, span.to]).toEqual([at('14:00'), at('17:00')])
  })

  it('follows the route and the departure on screen', () => {
    const route = view.routes[0]
    const later = replayRoute(route, readField(SAMPLE_FOG), '2026-12-20T15:30:00+05:30', 1)
    expect(clockOf(regionIso(tripSpan(later).to))).toBe('19:49')
    const slower = { ...route, api: { ...route.api, arrival: '2026-12-20T18:40:00+05:30' } }
    expect(clockOf(regionIso(tripSpan(slower).to))).toBe('18:40')
  })
})

describe('the playhead', () => {
  let frames: FrameRequestCallback[] = []
  const run = (from: number, count: number) => {
    for (let i = 0; i < count; i++) frames.splice(0).forEach((frame) => frame(from + i * 100))
  }
  const start = () => {
    frames = []
    vi.stubGlobal('requestAnimationFrame', (frame: FrameRequestCallback) => frames.push(frame))
    vi.stubGlobal('cancelAnimationFrame', () => (frames = []))
    return new ForecastClock()
  }
  afterEach(() => vi.unstubAllGlobals())

  it('ends at the arrival and no later', () => {
    const clock = start()
    let latest = 0
    clock.subscribe(() => (latest = Math.max(latest, clock.read().time ?? 0)))
    clock.play(at('14:00'), at('18:19'))
    run(0, 400)
    expect(clock.read()).toEqual({ time: at('18:19'), playing: false })
    expect(latest).toBe(at('18:19'))
  })

  it('is brought inside when a change of route or departure moves the ends', () => {
    const clock = start()
    clock.set(at('18:19'))
    clock.setRange({ from: at('14:00'), to: at('18:05') })
    expect(clock.read().time).toBe(at('18:05'))
    clock.setRange({ from: at('18:30'), to: at('22:00') })
    expect(clock.read().time).toBe(at('18:30'))
    clock.setRange({ from: at('14:00'), to: at('22:00') })
    expect(clock.read().time).toBe(at('18:30'))
  })

  it('plays on to the new end when they move under way', () => {
    const clock = start()
    clock.play(at('14:00'), at('18:19'))
    run(0, 20)
    clock.setRange({ from: at('14:00'), to: at('17:00') })
    expect(clock.read().playing).toBe(true)
    run(5000, 400)
    expect(clock.read()).toEqual({ time: at('17:00'), playing: false })
  })
})

describe('a forecast that ends before the arrival', () => {
  const expires = '2026-12-20T17:00:00+05:30'
  const expired = () => {
    const response = { ...tripAt('14:00', '18:19'), forecast: forecast(expires) }
    for (const route of response.routes) {
      for (const s of route.segments!) if (Date.parse(s.exit) > Date.parse(expires)) Object.assign(s, { exposure: null, exposure_status: 'outside_horizon' })
      route.exposure = { ...route.exposure, value: null, status: 'outside_horizon' }
    }
    return buildJourney({ ...response, recommended: null }, null)
  }

  it('is unavailable from its end to the arrival, and known before', () => {
    const view = expired()
    for (const route of view.routes) {
      expect(route.forecast).toBe('partial')
      expect(conditionAt(route, view.forecast, at('14:20'))).toMatchObject({ expired: false })
      expect(conditionAt(route, view.forecast, at('14:20')).level).not.toBe('unknown')
      for (const time of ['17:01', '17:40', '18:19']) expect(conditionAt(route, view.forecast, at(time))).toMatchObject({ level: 'unknown', expired: true })
    }
  })

  it('still plays to the arrival', () => {
    expect(tripSpan(expired().routes[0]).to).toBe(at('18:19'))
  })

  it('does not trust a segment drawn as known past the end', () => {
    const view = buildJourney({ ...tripAt('14:00', '18:19'), forecast: forecast(expires) }, null)
    expect(conditionAt(view.routes[0], view.forecast, at('17:30')).level).toBe('unknown')
  })

  it('keeps even a short unknown end of the trip', () => {
    const response = tripAt('14:00', '18:19')
    const last = response.routes[0].segments!
    for (const s of last.slice(-1)) Object.assign(s, { duration_s: 40, exposure: null, exposure_status: 'outside_horizon' })
    const route = buildJourney(response, null).routes.find((r) => r.id === response.routes[0].id)!
    expect(route.stretches.at(-1)!.level).toBe('unknown')
  })
})
