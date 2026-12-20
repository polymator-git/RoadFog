import { describe, expect, it } from 'vitest'
import { errorFromBody } from '../src/api/errors'
import { coverageText } from '../src/lib/describe'
import { SAMPLE_TRIP } from './sample'

const AGRA = { name: 'Agra', area: 'Uttar Pradesh', lat: 27.1767, lon: 78.0081 }
const KATHMANDU = { name: 'Kathmandu', area: 'Nepal', lat: 27.7172, lon: 85.324 }
const refusal = (code: string, origin: object, destination: object) =>
  errorFromBody(422, { detail: { code, message: 'x', points: { origin, destination } } })

describe('coverage refusals', () => {
  it('say a place in India is beyond the road map, not abroad', () => {
    const error = refusal('outside_coverage', { in_india: true, covered: true }, { in_india: true, covered: false })
    expect(error.kind).toBe('outside_coverage')
    const text = coverageText(error, { ...SAMPLE_TRIP, destination: AGRA })
    expect(text.title).toBe('No road map for Agra yet')
    expect(text.help).toContain('Agra is in India')
    expect(text.help).not.toMatch(/outside India|India only/)
  })
  it('say which place is outside India', () => {
    const error = refusal('outside_india', { in_india: true, covered: true }, { in_india: false, covered: false })
    expect(error.kind).toBe('outside_india')
    expect(coverageText(error, { ...SAMPLE_TRIP, destination: KATHMANDU }).title).toBe('Kathmandu is outside India')
  })
  it('name both ends when neither is covered', () => {
    const error = refusal('outside_coverage', { in_india: true, covered: false }, { in_india: true, covered: false })
    expect(coverageText(error, SAMPLE_TRIP).title).toBe('No road map for these places yet')
  })
  it('explain two places on different road maps', () => {
    const error = refusal('outside_coverage', { in_india: true, covered: true }, { in_india: true, covered: true })
    expect(coverageText(error, SAMPLE_TRIP).title).toBe('These places are on different road maps')
  })
  it('fall back when an older server sends no details', () => {
    const error = errorFromBody(422, { detail: { code: 'outside_coverage', message: 'no built region covers both' } })
    expect(coverageText(error, SAMPLE_TRIP).title).toBe('That trip is outside the road map')
  })
})
