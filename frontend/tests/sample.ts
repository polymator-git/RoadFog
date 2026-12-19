import type { OptimizeResponse } from '../src/api/types'
import { demoFogPatches } from '../src/lib/demoFog'
import { PLACES } from '../src/lib/places'
import { buildRequest, NEW_TRIP, type TripForm } from '../src/state/journeyContext'

// Answers from the real routing engine for one Delhi to Chandigarh trip with
// SYNTHETIC fog. Neighbouring segments of the same road and fog level were
// merged for size; scripts/record-fixtures.mjs records them again.

export const SAMPLE_TRIP: TripForm = {
  ...NEW_TRIP,
  origin: PLACES[0],
  destination: PLACES[1],
  when: 'flexible',
  date: '2026-12-20',
  earliest: '06:00',
  latest: '10:00',
  detourMinutes: 60,
}

const request = buildRequest(SAMPLE_TRIP)
/** The fog the recordings were made with. */
export const SAMPLE_FOG = demoFogPatches(request.origin, request.destination, request.departure_time, request.latest_departure)

const files = import.meta.glob<OptimizeResponse>('./fixtures/*.json', { import: 'default', eager: true })
/** By name: "window", or a departure such as "0630". */
export const RECORDED = Object.fromEntries(Object.entries(files).map(([path, response]) => [path.slice('./fixtures/'.length, -'.json'.length), response]))
