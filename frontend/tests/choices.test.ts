import { describe, expect, it } from 'vitest'
import type { OptimizeResponse } from '../src/api/types'
import { versus } from '../src/lib/describe'
import { buildJourney } from '../src/lib/journey'
import { buildRequest, detourFor, MAX_ROUTES } from '../src/state/journeyContext'
import { RECORDED, SAMPLE_TRIP } from './sample'

/** A recorded answer with a slower, longer, foggier road next to the recommended one. */
function withAlternative(): OptimizeResponse {
  const response = structuredClone(RECORDED['0600'])
  const best = response.routes.find((r) => r.id === response.recommended)!
  const other = { ...structuredClone(best), id: 'r9', roles: ['alternative' as const], drive_s: best.drive_s + 1212, length_m: best.length_m + 16_411, exposure: { ...best.exposure, value: best.exposure.value! * 1.5 } }
  return { ...response, routes: [...response.routes, other] }
}

describe('comparing routes', () => {
  it('asks for at most three', () => {
    const { options } = buildRequest(SAMPLE_TRIP)
    expect(options.max_routes).toBe(3)
    expect(options.alternatives).toBe(MAX_ROUTES - 1)
  })

  it('sets time, distance and exposure against the recommended route', () => {
    const view = buildJourney(withAlternative(), null)
    const of = (id: string) => versus(view.routes.find((r) => r.id === id)!, view)
    expect(of('r9')).toEqual({ time: '+20 min', road: '16 km more', fog: '50% higher exposure' })
    expect(of(view.recommendedId!)).toBeNull()
  })

  it('makes no claim about fog that is not known', () => {
    const response = withAlternative()
    response.routes.at(-1)!.exposure = { ...response.routes.at(-1)!.exposure, value: null, status: 'unavailable' }
    const view = buildJourney(response, null)
    expect(versus(view.routes.find((r) => r.id === 'r9')!, view)!.fog).toBeNull()
  })

  it('carries the server’s reason when fewer routes fit', () => {
    const choices = { wanted: 3, found: 1, reason: 'detour_limit' as const, message: 'x', next_extra_s: 3100 }
    expect(buildJourney({ ...RECORDED['0600'], choices }, null).choices).toEqual(choices)
    expect(buildJourney(RECORDED['0600'], null).choices).toBeNull()
  })

  it('offers the smallest allowance that lets the next road in', () => {
    expect([1211, 1800, 1801, 7200, 7300, 35_990, 36_001].map(detourFor)).toEqual([30, 30, 45, 120, 150, 600, null])
  })
})
