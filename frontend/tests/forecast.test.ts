import { describe, expect, it } from 'vitest'
import { demoFogPatches } from '../src/lib/demoFog'
import { intensityAt, momentAt, readField, replayRoute, routeProfile, routeRaster } from '../src/lib/fogField'
import { buildJourney } from '../src/lib/journey'
import { PLACES } from '../src/lib/places'
import { fogFeatures } from '../src/map/mapStyle'
import { RECORDED, SAMPLE_FOG } from './sample'

const open = (name: string) => RECORDED[name]
const field = readField(SAMPLE_FOG)
const TIMES = ['0600', '0630', '0700', '0730', '0800', '0830', '0900', '0930', '1000']

describe('replaying a route against the known fog field', () => {
  it.each(TIMES)('matches the routing engine for every route leaving at %s', (time) => {
    const view = buildJourney(open(time), null)
    for (const route of view.routes) {
      const replayed = replayRoute(route, field, route.api.departure, 1).api.exposure.value!
      const engine = route.api.exposure.value!
      expect(Math.abs(replayed - engine)).toBeLessThan(Math.max(25, engine * 0.04))
    }
  })

  it('predicts what the engine finds for the same road at another departure', () => {
    const early = buildJourney(open('0600'), null).routes.find((r) => r.api.roles.includes('fastest'))!
    for (const time of TIMES) {
      const engine = open(time).routes.find((r) => r.roles.includes('fastest'))!
      const replayed = replayRoute(early, field, engine.departure, 1)
      expect(Math.abs(replayed.api.exposure.value! - engine.exposure.value!)).toBeLessThan(Math.max(25, engine.exposure.value! * 0.04))
      expect(replayed.api.arrival.slice(0, 16)).toBe(engine.arrival.slice(0, 16))
    }
  })
})

describe('the vehicle', () => {
  const route = buildJourney(open('0600'), null).routes[0]
  it('starts and ends where the route does and never goes backwards', () => {
    expect(momentAt(route, -500)!.metres).toBe(0)
    momentAt(route, 1e9)!.point.forEach((x, i) => expect(x).toBeCloseTo(route.line.at(-1)![i], 4))
    let last = -1
    for (let s = 0; s <= route.api.drive_s; s += 97) {
      const { metres } = momentAt(route, s)!
      expect(metres).toBeGreaterThanOrEqual(last)
      last = metres
    }
    expect(routeProfile(route.api).at(-1)!.m).toBeCloseTo(route.api.length_m, -2)
  })
})

describe('the fog field', () => {
  it('follows the engine: discs add up, start is inside and end is outside', () => {
    const disc = { lat: 29, lon: 77, radius_m: 1000, intensity: 0.4, start: '2026-12-20T06:00:00+05:30', end: '2026-12-20T07:00:00+05:30' }
    const two = readField([disc, disc])
    const at = (time: string) => intensityAt(two, { lat: 29, lon: 77 }, Date.parse(`2026-12-20T${time}:00+05:30`))
    expect(at('06:00')).toBeCloseTo(0.8)
    expect(at('05:59')).toBe(0)
    expect(at('07:00')).toBe(0)
    expect(intensityAt(two, { lat: 29.02, lon: 77 }, Date.parse(disc.start))).toBe(0)
  })

  it('is drawn whole: every patch, for exactly the time it lasts', () => {
    const { features } = fogFeatures(field)
    expect(features.map((f) => [f.properties!.start, f.properties!.end])).toEqual(field.discs.map((d) => [d.start, d.end]))
    for (const f of features) expect(f.properties!.size).toBeGreaterThan(0)
    expect(fogFeatures(null).features).toHaveLength(0)
  })

  it('agrees with the chart drawn from it', () => {
    const route = buildJourney(open('0600'), null).routes[0]
    const from = Date.parse('2026-12-20T06:00:00+05:30')
    const raster = routeRaster(route, field, from, from + 8 * 3_600_000, 80, 40)
    expect(Math.max(...raster)).toBeGreaterThan(0.5)
    // By the last column every bank of this scenario has gone.
    expect(Array.from({ length: 40 }, (_, row) => raster[row * 80 + 79])).toEqual(Array(40).fill(0))
  })

  it.each(PLACES.slice(1))('never sends more patches than the API accepts, Delhi to $name', (place) => {
    for (const [a, b] of [['2026-12-20T05:00:00+05:30', '2026-12-21T04:00:00+05:30'], ['2026-12-20T23:30:00+05:30', undefined]] as const) {
      const patches = demoFogPatches(PLACES[0], place, a, b)
      expect(patches.length).toBeLessThanOrEqual(100)
      for (const p of patches) expect(Date.parse(p.end)).toBeGreaterThan(Date.parse(p.start))
    }
  })
})
