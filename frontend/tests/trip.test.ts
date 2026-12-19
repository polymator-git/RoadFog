import { describe, expect, it } from 'vitest'
import { ApiError, errorFromBody } from '../src/api/errors'
import { adviceText, exposureShort, verdict } from '../src/lib/describe'
import { buildJourney } from '../src/lib/journey'
import { buildRequest, isComplete, NEW_TRIP, settleNow, toRequestWindow } from '../src/state/journeyContext'
import { LABEL, placeLabels } from '../src/map/labels'
import { RECORDED, SAMPLE_TRIP } from './sample'

const journeys = Object.entries(RECORDED).map(([name, response]) => [name, buildJourney(response, null)] as const)
const journey = (name: string) => journeys.find(([n]) => n === name)![1]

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
