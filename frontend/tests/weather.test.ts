import { describe, expect, it } from 'vitest'
import type { ForecastFieldResponse } from '../src/api/types'
import { DESIGNS } from '../src/design/tokens'
import { buildJourney } from '../src/lib/journey'
import { areaAround, corners, coverageEdge, fogClass, frameAt, opacityOf, readWeather, resample } from '../src/lib/weatherField'
import { buildMapStyle, type MapContent } from '../src/map/mapStyle'
import { WeatherContent } from '../src/map/weatherLayers'
import { RECORDED } from './sample'

/** Two rows of three quarter-degree squares; the north-east one has no forecast. */
const answer = (changes: Partial<ForecastFieldResponse> = {}): ForecastFieldResponse => ({
  status: 'partial', synthetic: false, provider: 'open-meteo', weather_model: 'best_match', retrieved_at: '2026-12-20T08:00:00+00:00',
  age_s: 0, stale: false, valid_from: '2026-12-20T00:00:00+00:00', valid_to: '2026-12-27T00:00:00+00:00', fog_coverage: 0.83,
  grid: { south: 29, west: 76, step_deg: 0.25, rows: 2, columns: 3 },
  classes: [{ level: 'none', from_index: 0 }, { level: 'light', from_index: 5 }, { level: 'moderate', from_index: 33.3 }, { level: 'dense', from_index: 66.7 }],
  frames: [8, 9, 10].map((hour) => ({
    valid_time: `2026-12-20T${String(hour).padStart(2, '0')}:00:00+00:00`,
    cloud_cover_percent: [100, 100, 100, 0, 0, 0], visibility_m: [300, 300, 300, 20000, 20000, null], fog_index: [97, 97, 97, 0, 0, null],
  })),
  ...changes,
})

describe('the area forecast', () => {
  const field = readWeather(answer())

  it('uses the nearest forecast hour, and none once it has ended', () => {
    const at = (time: string) => frameAt(field, Date.parse(`2026-12-20T${time}:00+05:30`))
    expect(at('14:00')!.time).toBe(Date.parse('2026-12-20T09:00:00Z'))
    expect(at('13:59')!.time).toBe(Date.parse('2026-12-20T08:00:00Z'))
    expect(at('15:59')!.time).toBe(Date.parse('2026-12-20T10:00:00Z'))
    expect(at('16:00')).toBeNull()
    expect(at('12:00')).toBeNull()
  })

  it('classifies fog as the routes are, with unknown apart from none', () => {
    expect([null, 0, 4.9, 5, 40, 90].map((x) => fogClass(field.source, x))).toEqual(['unknown', 'none', 'none', 'light', 'moderate', 'dense'])
  })

  it('paints known squares only, with north at the top', () => {
    const [w, h] = [30, 20]
    const pixels = resample(field.source, field.frames[0].values.fog, w, h)
    const pixel = (x: number, y: number) => pixels[y * w + x]
    expect(pixel(2, h - 1)).toBeCloseTo(97)
    expect(pixel(2, 0)).toBeCloseTo(0)
    for (let x = 20; x < w; x++) expect(pixel(x, 2)).toBeNaN()
    expect(opacityOf(field.source, 'fog', NaN)).toBe(0)
    expect(opacityOf(field.source, 'fog', 97)).toBeGreaterThan(opacityOf(field.source, 'fog', 10))
    expect(opacityOf(field.source, 'clouds', 100)).toBeGreaterThan(opacityOf(field.source, 'clouds', 40))
    expect(corners(field.source)[0]).toEqual([76, 29.5])
  })

  it('outlines what is covered, around the gap', () => {
    // A full 3 by 2 block has 10 outer sides; taking out a corner keeps 10.
    expect(coverageEdge(field.source, field.frames[0].values.fog)).toHaveLength(10)
    expect(coverageEdge(field.source, Array(6).fill(null))).toHaveLength(0)
  })

  it('knows which layers have nothing to show', () => {
    const none = answer().frames.map((f) => ({ ...f, cloud_cover_percent: Array(6).fill(null) }))
    expect(readWeather(answer({ frames: none })).has).toEqual({ clouds: false, fog: true })
  })

  it('asks alike for similar trips', () => {
    expect(areaAround([[[28.61, 77.2], [30.73, 76.78]]])).toEqual(areaAround([[[28.63, 77.18], [30.74, 76.79]]]))
    expect(areaAround([[]])).toBeNull()
  })
})

describe('the map layers', () => {
  const view = buildJourney(RECORDED['0600'], null)
  const style = (layers: MapContent['layers'], roadsOnly: boolean) => {
    const weather = new WeatherContent()
    weather.pictures.fog.front = weather.pictures.clouds.front = 'a'
    const content: MapContent = { routes: view.routes, shown: view.routes[0], field: null, time: null, layers, weather, roadsOnly, clear: { type: 'FeatureCollection', features: [] } }
    return buildMapStyle(DESIGNS.light, content)
  }
  const visible = (s: ReturnType<typeof style>, id: string) => {
    const layer = s.layers.find((l) => l.id === id)!
    return layer.type === 'raster' ? layer.paint!['raster-opacity'] === 1 : layer.layout?.visibility !== 'none'
  }

  it.each([[true, false], [false, true], [true, true], [false, false]])('switches fog (%s) and clouds (%s) apart', (fog, clouds) => {
    const s = style({ fog, clouds, others: true }, false)
    expect([visible(s, 'weather-fog-a'), visible(s, 'weather-clouds-a')]).toEqual([fog, clouds])
  })

  it('draws fog along the roads only while there is no area forecast', () => {
    expect(visible(style({ fog: true, clouds: false, others: true }, true), 'fog-on-roads')).toBe(true)
    expect(visible(style({ fog: true, clouds: false, others: true }, false), 'fog-on-roads')).toBe(false)
    expect(visible(style({ fog: false, clouds: false, others: true }, true), 'fog-on-roads')).toBe(false)
  })

  it('keeps the route’s own fog and unknown stretches on top, whatever is switched on', () => {
    for (const on of [true, false]) {
      const s = style({ fog: on, clouds: on, others: true }, false)
      const order = s.layers.map((l) => l.id)
      for (const id of ['level-fill', 'level-unknown']) {
        expect(visible(s, id)).toBe(true)
        expect(order.indexOf(id)).toBeGreaterThan(order.indexOf('weather-fog-b'))
      }
    }
  })
})
