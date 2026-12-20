import { describe, expect, it } from 'vitest'
import type { ApiRoute, ApiSegment } from '../src/api/types'
import { DESIGNS } from '../src/design/tokens'
import { fogAheadText, fogProfile, nextFog, segmentInfo } from '../src/lib/fogProfile'
import { buildRoute, levelOf } from '../src/lib/journey'
import { whyText } from '../src/lib/scoring'
import { bandOf, BANDS } from '../src/lib/visibility'
import { buildMapStyle, routeFeatures, segmentFeatures, type MapContent } from '../src/map/mapStyle'
import { WeatherContent } from '../src/map/weatherLayers'
import { buildRequest, DEMO_MODEL } from '../src/state/journeyContext'
import { SAMPLE_TRIP } from './sample'

/** Severity (fog-risk seconds per second) as the server prices it: backend pathfinding/visibility.py. */
const ANCHORS: [number, number][] = [[1000, 0], [500, 0.25], [200, 1], [50, 3]]
function severity(m: number): number {
  if (m >= 1000) return 0
  if (m <= 50) return 3
  for (let i = 1; i < ANCHORS.length; i++) {
    const [v1, s1] = ANCHORS[i - 1]
    const [v2, s2] = ANCHORS[i]
    if (m >= v2) return s1 + ((Math.log(m) - Math.log(v1)) / (Math.log(v2) - Math.log(v1))) * (s2 - s1)
  }
  return 3
}

/** One minute and one kilometre per segment, at these visibilities (null: no forecast). */
function route(visibilities: (number | null)[], extra: Partial<ApiRoute> = {}): ApiRoute {
  const segments: ApiSegment[] = visibilities.map((v, i) => ({
    road_class: 'trunk', name: i < 2 ? 'NH44' : null,
    entry: `2026-12-21T06:${String(i).padStart(2, '0')}:00+05:30`, exit: `2026-12-21T06:${String(i + 1).padStart(2, '0')}:00+05:30`,
    length_m: 1000, duration_s: 60,
    exposure: v === null ? null : severity(v) * 60, exposure_status: v === null ? 'unavailable' : 'ok',
    geometry_start: i, predicted_visibility_m: v,
    visibility_band: v === null ? 'unknown' : bandOf(v) as ApiSegment['visibility_band'],
    fog_risk_rate: v === null ? null : severity(v),
    data_valid_time: v === null ? null : `2026-12-21T06:${String(i).padStart(2, '0')}:30+05:30`,
    data_source: 'simulated-scenario',
  }))
  const exposure = segments.reduce((a, s) => a + (s.exposure ?? 0), 0)
  return {
    id: 'r0', roles: ['fastest'], explanation: '', departure: '2026-12-21T06:00:00+05:30', arrival: '2026-12-21T06:10:00+05:30',
    wait_s: 0, drive_s: 60 * segments.length, total_s: 60 * segments.length, length_m: 1000 * segments.length,
    exposure: { value: exposure, status: 'ok', units: 'fog-risk seconds', synthetic: true },
    objective: { value: 1, time: 1, distance: 0, exposure: 0, rankable: true }, approximate: false, valid: true,
    geometry: Array.from({ length: segments.length + 1 }, (_, i) => [30 + i * 0.01, 77] as [number, number]),
    segments,
    ...extra,
  }
}

describe('the visibility scale', () => {
  it('follows the IMD fog categories', () => {
    expect([5000, 1000, 999, 500, 499, 200, 199, 50, 49, null].map(bandOf)).toEqual([
      'clear', 'clear', 'shallow', 'shallow', 'moderate', 'moderate', 'dense', 'dense', 'very_dense', 'unknown',
    ])
  })
  it('has a colour for every band in both themes', () => {
    for (const design of Object.values(DESIGNS)) for (const band of BANDS) expect(design.fog[band.id]).toMatch(/^#[0-9a-f]{6}$/)
  })
})

describe('route colours follow the prediction for each segment', () => {
  const visibilities = [5000, 800, 300, 120, 30, null]
  const api = route(visibilities)

  it('levels each segment by its predicted visibility', () => {
    expect(api.segments!.map((s) => levelOf(s, 1))).toEqual(['clear', 'shallow', 'moderate', 'dense', 'very_dense', 'unknown'])
  })

  it('paints each stretch of the chosen route in its band colour', () => {
    const view = buildRoute(api, 'Recommended', 1)
    const features = routeFeatures([view], view).features.filter((f) => f.properties!.level !== 'whole')
    expect(features.map((f) => f.properties!.level)).toEqual(['clear', 'shallow', 'moderate', 'dense', 'very_dense', 'unknown'])
    const content: MapContent = { routes: [view], shown: view, field: null, time: null, layers: { fog: true, clouds: false, others: true }, weather: new WeatherContent(), roadsOnly: true, clear: { type: 'FeatureCollection', features: [] } }
    for (const design of Object.values(DESIGNS)) {
      const fill = buildMapStyle(design, content).layers.find((l) => l.id === 'level-fill') as { paint: { 'line-color': unknown[] } }
      const match = fill.paint['line-color']
      for (const band of BANDS) expect(match[match.indexOf(band.id) + 1]).toBe(design.fog[band.id])
    }
  })

  it('shows other routes only where they have fog', () => {
    const chosen = buildRoute(route([5000]), 'Recommended', 1)
    const other = { ...buildRoute(api, 'Alternative', 1), id: 'r1' }
    const levels = routeFeatures([chosen, other], chosen).features.filter((f) => f.properties!.route === 'r1').map((f) => f.properties!.level)
    expect(levels).toEqual(['whole', 'shallow', 'moderate', 'dense', 'very_dense'])
  })

  it('gives every segment its own feature for the popup', () => {
    const view = buildRoute(api, 'Recommended', 1)
    expect(segmentFeatures(view).features.map((f) => f.properties!.i)).toEqual([0, 1, 2, 3, 4, 5])
  })
})

describe('what a tap on a segment says', () => {
  it('gives visibility, intensity, the forecast time and when you get there', () => {
    const info = segmentInfo(route([5000, 5000, 150]), 2)!
    expect(info.title).toBe('Dense fog')
    expect(Object.fromEntries(info.rows)).toMatchObject({
      Visibility: '150 m', 'Fog intensity': '1.42 (0 clear – 3 worst)', 'Forecast for': '06:02', 'You get here': '06:02, after 2.0 km',
      Source: 'Simulated scenario (not a forecast)',
    })
  })
  it('gives the station model’s probability, which has no visibility', () => {
    const api = route([5000])
    api.segments![0] = { ...api.segments![0], predicted_visibility_m: null, visibility_band: 'shallow', fog_probability: 0.62, data_source: 'station-model' }
    const info = segmentInfo(api, 0)!
    expect(info.title).toBe('Shallow fog')
    expect(Object.fromEntries(info.rows)['Fog under 1 km']).toBe('62% likely')
  })
})

describe('fog along the route', () => {
  it('finds the next low-visibility stretch, its worst and its length', () => {
    const profile = fogProfile(route([5000, 5000, 800, 120, 800, 5000]))
    const ahead = nextFog(profile)!
    expect(ahead).toMatchObject({ afterS: 120, afterM: 2000, level: 'dense', visibilityM: 120, lastsM: 3000 })
    expect(fogAheadText(ahead)).toBe('Dense fog (down to 120 m) in 2 min, 2.0 km from the start, for 3.0 km')
    expect(nextFog(profile, 6 * 60)).toBeNull()
  })
  it('says so when there is none', () => {
    expect(fogAheadText(nextFog(fogProfile(route([5000, 3000]))))).toBe('No visibility under 1 km predicted on this route')
  })
  it('keeps exposure consistent with the visibility on each segment', () => {
    const api = route([5000, 800, 300, 120, 30])
    const fromProfile = fogProfile(api).reduce((sum, p) => sum + (p.rate ?? 0) * (p.endS - p.startS), 0)
    expect(fromProfile).toBeCloseTo(api.exposure.value!, 6)
  })
})

describe('why a route wins', () => {
  const fast = buildRoute(route([5000, 80, 80, 5000], { id: 'r0' }), 'Fastest', 1)
  const safe = buildRoute(route([5000, 5000, 5000, 5000, 5000], { id: 'r1', roles: ['lowest_exposure'] }), 'Recommended', 1)
  fast.name = 'via NH44'
  safe.name = 'via Yamunanagar'
  it('puts the time saved against the fog risk, and says at what weight it would flip', () => {
    fast.api.cost_breakdown = { time_s: 240, distance_s: 0, fog_s: 300, total_s: 540, fog_weight: 1 }
    safe.api.cost_breakdown = { time_s: 300, distance_s: 0, fog_s: 0, total_s: 300, fog_weight: 1 }
    fast.api.vs_recommended = { extra_drive_s: -60, extra_m: -1000, exposure_change: 300, exposure_change_ratio: null, shared_road_ratio: 0.5, break_even_fog_weight: 0.2 }
    expect(whyText(fast, safe, 1)).toBe(
      'Fastest (via NH44) is 1 min quicker but has 5 min more fog risk: 4 min more in total. It would win only if fog counted less than ×0.2 (you chose ×1).',
    )
  })
})

describe('demo requests', () => {
  it('name the simulation, never a forecast model', () => {
    const body = buildRequest({ ...SAMPLE_TRIP, when: 'at', demo: { scenario: 'C', title: 'C', visibilityM: 60, snapshot: true } })
    expect(body.exposure).toEqual({ model: DEMO_MODEL, scenario: 'C', scenario_visibility_m: 60, scenario_snapshot: true })
    expect(buildRequest({ ...SAMPLE_TRIP, demo: null }).exposure).toBeUndefined()
  })
})

describe('fog risk in words', () => {
  it('reads as minutes when it shares the travel-time scale', async () => {
    const { exposureChange } = await import('../src/lib/describe')
    const view = { timeUnits: true, absoluteLevels: true, outdated: false, scales: null } as unknown as Parameters<typeof exposureChange>[2]
    expect(exposureChange(1813, 0, view)?.text).toBe('30 min of fog risk against none')
    const scored = { ...view, timeUnits: false } as typeof view
    expect(exposureChange(1813, 0, scored)?.text).toBe('1813 against 0')
  })
})
