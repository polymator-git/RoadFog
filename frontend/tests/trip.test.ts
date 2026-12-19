import { describe, expect, it } from 'vitest'
import { ApiError, errorFromBody } from '../src/api/errors'
import type { ForecastInfo } from '../src/api/types'
import { adviceText, exposureShort, forecastProblemText, forecastText, reasonText, tradeOff, verdict, versus, visibilityText } from '../src/lib/describe'
import { clockSince } from '../src/lib/time'
import { buildJourney } from '../src/lib/journey'
import { buildRequest, isComplete, NEW_TRIP, settleNow, toRequestWindow } from '../src/state/journeyContext'
import { LABEL, placeLabels } from '../src/map/labels'
import { RECORDED, SAMPLE_TRIP } from './sample'

const journeys = Object.entries(RECORDED).map(([name, response]) => [name, buildJourney(response, null)] as const)
const journey = (name: string) => journeys.find(([n]) => n === name)![1]

describe('clock times', () => {
  it('say when a drive ends on another day', () => {
    expect(clockSince('2026-12-20T14:00:00+05:30', '2026-12-20T18:19:00+05:30')).toBe('18:19')
    expect(clockSince('2026-12-20T22:00:00+05:30', '2026-12-21T02:15:00+05:30')).toBe('02:15 +1 day')
    expect(clockSince('2026-12-30T14:00:00+05:30', '2027-01-01T01:00:00+05:30')).toBe('01:00 +2 days')
  })
})

describe('requests', () => {
  it('sends a window only for a flexible departure', () => {
    expect(buildRequest(SAMPLE_TRIP).latest_departure).toBe('2026-12-20T10:00:00+05:30')
    expect(buildRequest({ ...SAMPLE_TRIP, when: 'at' }).latest_departure).toBeUndefined()
    expect(buildRequest(SAMPLE_TRIP, '2026-12-20T07:00:00+05:30').latest_departure).toBeUndefined()
  })
  it('reads a latest time before the earliest as the next day', () => {
    expect(toRequestWindow({ ...SAMPLE_TRIP, earliest: '22:00', latest: '05:00' })).toEqual(['2026-12-20T22:00:00+05:30', '2026-12-21T05:00:00+05:30'])
  })
  it('sends vehicle limits only for vehicles that show them', () => {
    const size = { height_m: 3.8 }
    expect(buildRequest({ ...SAMPLE_TRIP, vehicle: 'hgv', size }).vehicle).toEqual({ mode: 'hgv', height_m: 3.8 })
    expect(buildRequest({ ...SAMPLE_TRIP, vehicle: 'motorcar', size }).vehicle).toEqual({ mode: 'motorcar' })
  })
  it('fixes "now" when searching, and needs no date before that', () => {
    const now = { ...NEW_TRIP, origin: SAMPLE_TRIP.origin, destination: SAMPLE_TRIP.destination, when: 'now' as const }
    expect(isComplete(now)).toBe(true)
    expect(settleNow(now).earliest).toMatch(/^\d\d:\d\d$/)
  })
})

describe('wording', () => {
  it.each(journeys)('never turns exposure into minutes, chances or safety (%s)', (_, view) => {
    const text = [
      ...view.routes.flatMap((r) => [verdict(r, view), exposureShort(r, view)]),
      ...(view.advice ? Object.values(adviceText(view.advice, view)) : []),
    ].join('\n')
    expect(text).not.toMatch(/min(utes)? (in|of) fog|probab|chance|risk|accident|\bsafe/i)
  })
  it('states the trade-off of a slower recommendation', () => {
    const view = journey('0600')
    const best = view.routes[0]
    expect(best.id).toBe(view.recommendedId)
    expect(verdict(best, view)).toMatch(/longer than the fastest route, for \d+% lower predicted fog exposure\./)
  })
  it('does not call an unknown forecast clear', () => {
    const response = structuredClone(Object.values(RECORDED)[0])
    for (const r of response.routes) {
      r.exposure = { ...r.exposure, value: null, status: 'unavailable' }
      for (const s of r.segments!) Object.assign(s, { exposure: null, exposure_status: 'unavailable' })
    }
    const view = buildJourney({ ...response, recommended: null }, null)
    expect(view.routes[0].forecast).toBe('none')
    expect(exposureShort(view.routes[0], view)).toBe('No forecast')
    expect(verdict(view.routes[0], view)).toContain('can’t be compared')
  })
})

describe('errors', () => {
  it('reads both error shapes of the API', () => {
    expect(errorFromBody(422, { detail: { code: 'outside_coverage', message: 'x' } }).kind).toBe('outside_coverage')
    expect(errorFromBody(422, { detail: [{ msg: 'bad time' }] })).toMatchObject({ kind: 'invalid', message: 'bad time' })
    expect(errorFromBody(504, null)).toBeInstanceOf(ApiError)
  })
})

describe('map labels', () => {
  it.each(journeys)('stay in view and apart (%s)', (_, view) => {
    const area = { left: 8, top: 84, right: 326, bottom: 480 }
    // A plain projection that fits the trip into the area.
    const project = (lat: number, lon: number) => ({ x: 190 + (lon - 77) * 150, y: 470 - ((lat - 28.6) / 2.2) * 370 })
    const spots = placeLabels({ routes: view.routes, selectedId: view.recommendedId, project, view: area, taken: [] })
    expect(spots.map((s) => s.id)).toContain(view.recommendedId)
    const boxes = spots.map((s) => {
      const { x, y } = project(...s.at)
      const left = s.side === 'right' ? x : x - LABEL.width
      return { left, right: left + LABEL.width, top: y - LABEL.height, bottom: y }
    })
    for (const box of boxes) {
      expect(box.left).toBeGreaterThanOrEqual(area.left)
      expect(box.right).toBeLessThanOrEqual(area.right)
    }
    for (let i = 0; i < boxes.length; i++)
      for (let j = i + 1; j < boxes.length; j++) {
        const w = Math.min(boxes[i].right, boxes[j].right) - Math.max(boxes[i].left, boxes[j].left)
        const h = Math.min(boxes[i].bottom, boxes[j].bottom) - Math.max(boxes[i].top, boxes[j].top)
        expect(Math.max(0, w) * Math.max(0, h)).toBeLessThan(300)
      }
  })
})

describe('forecast details', () => {
  const recorded = () => structuredClone(RECORDED['0600'])
  it('carries the lowest visibility of a stretch through merging', () => {
    const response = recorded()
    const route = response.routes[0]
    route.segments!.forEach((s, i) => (s.predicted_visibility_m = 5000 - i))
    const view = buildJourney(response, null).routes.find((r) => r.id === route.id)!
    const lowest = 5000 - (route.segments!.length - 1)
    expect(Math.min(...view.runs.map((x) => x.visibilityM!))).toBe(lowest)
    expect(Math.min(...view.stretches.map((x) => x.visibilityM!))).toBe(lowest)
  })
  it('rounds visibility and stays silent without one', () => {
    expect(visibilityText(null)).toBeNull()
    expect(visibilityText(332)).toBe('Visibility down to about 350 m')
    expect(visibilityText(4700)).toBe('Visibility down to about 4.7 km')
    expect(visibilityText(24_140)).toBe('Visibility down to over 10 km')
  })
  it('keeps unknown stretches apart from clear ones', () => {
    const response = recorded()
    const middle = response.routes[0].segments!
    for (const s of middle.slice(0, 5)) Object.assign(s, { exposure: null, exposure_status: 'unavailable' })
    const view = buildJourney(response, null).routes.find((r) => r.id === response.routes[0].id)!
    expect(view.runs[0].level).toBe('unknown')
    expect(view.forecast).toBe('partial')
  })
  it('names the source of a real forecast only', () => {
    const info = { provider: 'open-meteo', weather_model: 'best_match', retrieved_at: '2026-12-20T05:10:00+05:30', age_s: 60, stale: false, missing_share: 0, valid_from: '', valid_to: '' }
    expect(forecastText(buildJourney({ ...recorded(), forecast: info }, null))).toBe('Open-Meteo forecast, loaded at 05:10')
    expect(forecastText(buildJourney(recorded(), null))).toBeNull()
  })
  it('compares and recommends nothing by an outdated forecast', () => {
    const info = { provider: 'open-meteo', weather_model: 'best_match', retrieved_at: '2026-12-20T05:10:00+05:30', age_s: 30_000, stale: true, missing_share: 0, valid_from: '', valid_to: '' }
    const view = buildJourney({ ...recorded(), recommended: null, forecast: info }, null)
    expect(view.outdated).toBe(true)
    for (const route of view.routes) {
      expect(verdict(route, view)).toMatch(/Fog isn’t compared: the forecast is out of date\.$/)
      expect(versus(route, view)?.fog ?? null).toBeNull()
      expect(exposureShort(route, view)).toBe('Old forecast')
      expect(tradeOff(route, view)?.exposure ?? null).toBeNull()
    }
    expect(reasonText(view, NEW_TRIP)).toContain('out of date')
  })
  it('says why a forecast is missing and when that ends', () => {
    const info = { provider: 'open-meteo', weather_model: 'best_match', retrieved_at: null, age_s: null, stale: false, missing_share: 1, valid_from: '', valid_to: '' }
    const text = (problem: ForecastInfo['problem']) =>
      forecastProblemText(buildJourney({ ...recorded(), forecast: { ...info, problem } }, null), Date.parse('2026-12-19T16:00:00+05:30'))
    expect(text(null)).toBeNull()
    expect(text({ reason: 'quota_exhausted', retry_at: '2026-12-20T05:30:10+05:30' })).toBe(
      'The weather service’s allowance is used up for now. New forecasts can load from 05:31 +1 day.',
    )
    expect(text({ reason: 'quota_exhausted', retry_at: null })).toBe('The weather service’s allowance is used up for now.')
    expect(text({ reason: 'service_unavailable', retry_at: null })).toBe('The weather service isn’t answering.')
  })
})
