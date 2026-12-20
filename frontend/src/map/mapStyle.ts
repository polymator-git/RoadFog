import type { FeatureCollection } from 'geojson'
import type { ExpressionSpecification, FilterSpecification, LayerSpecification, StyleSpecification } from 'maplibre-gl'
import type { Design } from '../design/tokens'
import type { FogField } from '../lib/fogField'
import { isFog, type RouteView } from '../lib/journey'
import type { MapLayers } from '../state/journeyContext'
import { weatherLayers, weatherSources, type WeatherContent } from './weatherLayers'

// FogRoute's own map style over OpenFreeMap vector tiles (OpenStreetMap data).
// The basemap stays quiet so three things read in order: the chosen route, the
// fog, the other routes.

const REGULAR = ['Noto Sans Regular']
const BOLD = ['Noto Sans Bold']
const NAME: ExpressionSpecification = ['coalesce', ['get', 'name:en'], ['get', 'name:latin'], ['get', 'name']]

const byZoom = (...stops: number[]) => ['interpolate', ['exponential', 1.4], ['zoom'], ...stops] as ExpressionSpecification
const classIn = (...classes: string[]): ExpressionSpecification => ['in', ['get', 'class'], ['literal', classes]]

export const ROUTE_HIT_LAYER = 'route-hit'
export const SEGMENT_HIT_LAYER = 'segment-hit'
export const ROUTES = 'routes'
/** The shown route's segments, one feature each, for asking what the forecast is at a point. */
export const SEGMENTS = 'segments'
export const FOG = 'fog'
/** Invisible symbols under our own pins and labels, so the map's place names move out of their way. */
export const KEEP_CLEAR = 'keep-clear'

export interface MapContent {
  routes: RouteView[]
  /** The selected route as drawn, which can be a replayed departure. */
  shown: RouteView | null
  field: FogField | null
  time: number | null
  layers: MapLayers
  weather: WeatherContent
  /** No area forecast to show: fog is then drawn as a haze along the roads it was sampled on. */
  roadsOnly: boolean
  clear: FeatureCollection
}

function baseLayers({ colors }: Design): LayerSpecification[] {
  const line = (id: string, classes: string[], color: string, width: ExpressionSpecification, minzoom: number): LayerSpecification => ({
    id,
    type: 'line',
    source: 'base',
    'source-layer': 'transportation',
    minzoom,
    filter: classIn(...classes),
    layout: { 'line-cap': 'round', 'line-join': 'round' },
    paint: { 'line-color': color, 'line-width': width },
  })
  const label = (id: string, filter: FilterSpecification, size: ExpressionSpecification | number, font: string[], minzoom: number): LayerSpecification => ({
    id,
    type: 'symbol',
    source: 'base',
    'source-layer': 'place',
    minzoom,
    filter,
    layout: {
      'text-field': NAME,
      'text-font': font,
      'text-size': size,
      'text-max-width': 8,
      'text-padding': 8,
      'text-variable-anchor': ['center', 'left', 'right', 'bottom', 'top'],
      'text-radial-offset': 0.9,
      'symbol-sort-key': ['get', 'rank'],
    },
    paint: { 'text-color': colors.mapLabel, 'text-halo-color': colors.land, 'text-halo-width': 1.6 },
  })
  const is = (cls: string): ExpressionSpecification => ['==', ['get', 'class'], cls]
  return [
    { id: 'land', type: 'background', paint: { 'background-color': colors.land } },
    { id: 'urban', type: 'fill', source: 'base', 'source-layer': 'landuse', filter: classIn('residential'), paint: { 'fill-color': colors.urban } },
    { id: 'green', type: 'fill', source: 'base', 'source-layer': 'landcover', filter: classIn('wood', 'forest'), paint: { 'fill-color': colors.green, 'fill-opacity': 0.85 } },
    { id: 'water', type: 'fill', source: 'base', 'source-layer': 'water', paint: { 'fill-color': colors.water } },
    { id: 'river', type: 'line', source: 'base', 'source-layer': 'waterway', filter: classIn('river'), paint: { 'line-color': colors.water, 'line-width': byZoom(6, 0.6, 12, 3) } },
    {
      id: 'state-line', type: 'line', source: 'base', 'source-layer': 'boundary',
      filter: ['all', ['==', ['get', 'admin_level'], 4], ['!=', ['get', 'maritime'], 1]],
      paint: { 'line-color': colors.mapLine, 'line-width': 0.8, 'line-opacity': 0.7, 'line-dasharray': [4, 4] },
    },
    line('road-minor', ['minor', 'service'], colors.road, byZoom(11, 0.6, 15, 5), 11),
    line('road-local', ['tertiary'], colors.road, byZoom(9, 0.5, 14, 6), 8),
    line('road-secondary', ['secondary'], colors.road, byZoom(8, 0.8, 14, 7), 7),
    line('road-primary', ['primary'], colors.road, byZoom(6, 0.8, 14, 8), 6),
    line('road-trunk', ['trunk', 'motorway'], colors.roadMajor, byZoom(5, 0.7, 8, 1.6, 14, 10), 4),
    {
      id: 'road-ref', type: 'symbol', source: 'base', 'source-layer': 'transportation_name', minzoom: 8,
      filter: ['all', ['has', 'ref'], classIn('motorway', 'trunk', 'primary')],
      layout: { 'symbol-placement': 'line', 'symbol-spacing': 420, 'text-field': ['get', 'ref'], 'text-font': REGULAR, 'text-size': 10, 'text-rotation-alignment': 'viewport' },
      paint: { 'text-color': colors.mapLabel, 'text-halo-color': colors.land, 'text-halo-width': 2, 'text-opacity': 0.8 },
    },
    label('village', is('village'), 11, REGULAR, 10),
    label('town', is('town'), byZoom(7, 10.5, 12, 14), REGULAR, 8),
    label('city', ['all', is('city'), ['>', ['coalesce', ['get', 'rank'], 9], 6]], byZoom(5, 10.5, 10, 15), REGULAR, 6),
    label('city-major', ['all', is('city'), ['<=', ['coalesce', ['get', 'rank'], 9], 6]], byZoom(5, 11.5, 10, 17), BOLD, 4),
  ]
}

/** Metres as pixels at zoom 0; the layer grows them with the map. */
const atZoom0 = (metres: number, lat: number) => metres / (78_271.5 * Math.cos((lat * Math.PI) / 180))

/** Each patch of the field as one soft disc: thick in the middle, fading out past its true edge. */
export function fogFeatures(field: FogField | null): FeatureCollection {
  return {
    type: 'FeatureCollection',
    features: (field?.discs ?? []).map(({ lat, lon, radius, intensity, start, end }) => ({
      type: 'Feature' as const,
      properties: { start, end, intensity, size: 1.4 * atZoom0(radius, lat) },
      geometry: { type: 'Point' as const, coordinates: [lon, lat] },
    })),
  }
}

export const FOG_LAYER = 'fog-mist'
export const fogFilter = (time: number | null): FilterSpecification => ['all', ['<=', ['get', 'start'], time ?? 0], ['>', ['get', 'end'], time ?? 0]]

/** `chosen` marks the selected route; its geometry is the real one even where routes share a road. Other routes only tell where their fog is. */
export function routeFeatures(routes: RouteView[], shown: RouteView | null): FeatureCollection {
  return {
    type: 'FeatureCollection',
    features: routes.flatMap((route) => {
      const chosen = route.id === shown?.id
      const drawn = chosen ? shown : route
      const coordinates = drawn.line.map(([lat, lon]) => [lon, lat])
      const whole = { level: 'whole', from: 0, to: coordinates.length - 1 }
      // The chosen route is coloured all along, clear stretches green; the others only show their fog.
      return [whole, ...drawn.runs.filter((run) => chosen || isFog(run.level))]
        .filter((run) => run.to > run.from)
        .map((run) => ({
          type: 'Feature' as const,
          properties: { route: route.id, level: run.level, chosen },
          geometry: { type: 'LineString' as const, coordinates: coordinates.slice(run.from, run.to + 1) },
        }))
    }),
  }
}

/** One line per segment of the shown route; `i` indexes `shown.api.segments`. */
export function segmentFeatures(shown: RouteView | null): FeatureCollection {
  const segments = shown?.api.segments ?? []
  const coordinates = (shown?.line ?? []).map(([lat, lon]) => [lon, lat])
  return {
    type: 'FeatureCollection',
    features: segments
      .map((segment, i) => ({ i, from: segment.geometry_start, to: segments[i + 1]?.geometry_start ?? coordinates.length - 1 }))
      .filter(({ from, to }) => to > from)
      .map(({ i, from, to }) => ({
        type: 'Feature' as const,
        properties: { i },
        geometry: { type: 'LineString' as const, coordinates: coordinates.slice(from, to + 1) },
      })),
  }
}

const byLevel = (values: Record<'clear' | 'shallow' | 'moderate' | 'dense' | 'very_dense', number | string>, otherwise: number | string): ExpressionSpecification =>
  ['match', ['get', 'level'], 'clear', values.clear, 'shallow', values.shallow, 'moderate', values.moderate, 'dense', values.dense, 'very_dense', values.very_dense, otherwise] as ExpressionSpecification

export function buildMapStyle(design: Design, content: MapContent): StyleSpecification {
  const { fog, colors } = design
  const { layers } = content
  const fogOnRoads = { visibility: layers.fog && content.roadsOnly ? 'visible' : 'none' } as const
  const round = { 'line-cap': 'round', 'line-join': 'round' } as const
  const whole: ExpressionSpecification = ['==', ['get', 'level'], 'whole']
  const chosen: ExpressionSpecification = ['==', ['get', 'chosen'], true]
  const other: ExpressionSpecification = ['==', ['get', 'chosen'], false]
  const foggy: FilterSpecification = ['all', chosen, ['!', whole], ['!=', ['get', 'level'], 'unknown']]
  const dense: FilterSpecification = ['in', ['get', 'level'], ['literal', ['dense', 'very_dense']]]
  const bandColour = byLevel({ clear: fog.clear, shallow: fog.shallow, moderate: fog.moderate, dense: fog.dense, very_dense: fog.very_dense }, fog.unknown)
  // Denser fog is also wider, so the level never depends on colour alone.
  const levelWidth = (extra: number): ExpressionSpecification => [
    'interpolate', ['exponential', 1.3], ['zoom'],
    6, ['+', extra, byLevel({ clear: 5.5, shallow: 6, moderate: 7.5, dense: 9, very_dense: 10.5 }, 6)],
    14, ['+', extra * 1.6, byLevel({ clear: 12, shallow: 12.5, moderate: 14, dense: 16, very_dense: 18 }, 12)],
  ]
  const base = baseLayers(design)
  const firstLabel = base.findIndex((layer) => layer.type === 'symbol')
  const others = { visibility: layers.others ? 'visible' : 'none' } as const
  const route: LayerSpecification[] = [
    ...weatherLayers(content.weather, layers, design),
    {
      id: 'fog-on-roads', type: 'line', source: ROUTES, filter: ['all', ['!', whole], ['!=', ['get', 'level'], 'unknown'], ['!=', ['get', 'level'], 'clear']], layout: { ...round, ...fogOnRoads },
      paint: {
        'line-color': fog.haze, 'line-width': byZoom(6, 26, 14, 90), 'line-blur': byZoom(6, 16, 14, 50),
        'line-opacity': byLevel({ clear: 0, shallow: 0.3, moderate: 0.5, dense: 0.7, very_dense: 0.85 }, 0),
      },
    },
    {
      id: FOG_LAYER, type: 'circle', source: FOG, filter: fogFilter(content.time), layout: { visibility: layers.fog ? 'visible' : 'none' },
      paint: {
        'circle-color': fog.haze,
        'circle-radius': ['interpolate', ['exponential', 2], ['zoom'], 0, ['get', 'size'], 20, ['*', 2 ** 20, ['get', 'size']]],
        'circle-blur': 1,
        'circle-opacity': ['min', 0.95, ['*', 2.2, ['get', 'intensity']]],
      },
    },
    { id: ROUTE_HIT_LAYER, type: 'line', source: ROUTES, filter: whole, layout: round, paint: { 'line-color': colors.land, 'line-opacity': 0, 'line-width': 30 } },
    // Dense and very dense fog glow, so the worst of the route is seen first, even zoomed out.
    {
      id: 'level-dense-glow', type: 'line', source: ROUTES, filter: layers.others ? dense : ['all', chosen, dense], layout: round,
      paint: {
        'line-color': byLevel({ clear: fog.dense, shallow: fog.dense, moderate: fog.dense, dense: fog.dense, very_dense: fog.very_dense }, fog.dense),
        'line-width': byZoom(6, 22, 14, 44), 'line-blur': byZoom(6, 8, 14, 18), 'line-opacity': 0.45,
      },
    },
    { id: 'other-case', type: 'line', source: ROUTES, filter: ['all', other, whole], layout: { ...round, ...others }, paint: { 'line-color': colors.altCase, 'line-width': byZoom(6, 6, 14, 13) } },
    { id: 'other-fill', type: 'line', source: ROUTES, filter: ['all', other, whole], layout: { ...round, ...others }, paint: { 'line-color': colors.alt, 'line-width': byZoom(6, 4, 14, 10) } },
    // Where the other routes meet fog, in the same colours, thinner than the chosen route.
    {
      id: 'other-level', type: 'line', source: ROUTES, filter: ['all', other, ['!', whole], ['!=', ['get', 'level'], 'unknown']], layout: { ...round, ...others },
      paint: { 'line-color': bandColour, 'line-width': byZoom(6, 5, 14, 11) },
    },
    { id: 'route-case', type: 'line', source: ROUTES, filter: ['all', chosen, whole], layout: round, paint: { 'line-color': colors.routeCase, 'line-width': byZoom(6, 8.5, 14, 17) } },
    { id: 'level-case', type: 'line', source: ROUTES, filter: foggy, layout: round, paint: { 'line-color': colors.routeCase, 'line-width': levelWidth(3) } },
    { id: 'route-fill', type: 'line', source: ROUTES, filter: ['all', chosen, whole], layout: round, paint: { 'line-color': colors.route, 'line-width': byZoom(6, 5.5, 14, 12) } },
    {
      id: 'level-fill', type: 'line', source: ROUTES, filter: foggy, layout: { 'line-cap': 'butt', 'line-join': 'round' },
      paint: {
        'line-color': bandColour,
        'line-width': levelWidth(0),
      },
    },
    { id: SEGMENT_HIT_LAYER, type: 'line', source: SEGMENTS, layout: round, paint: { 'line-color': colors.land, 'line-opacity': 0, 'line-width': 24 } },
    // Covers the route's own colour, so a stretch without a forecast cannot pass for a clear one.
    {
      id: 'level-unknown-gap', type: 'line', source: ROUTES, filter: ['all', chosen, ['==', ['get', 'level'], 'unknown']],
      layout: { 'line-cap': 'butt' }, paint: { 'line-color': colors.land, 'line-width': byZoom(6, 5.5, 14, 12) },
    },
    {
      id: 'level-unknown', type: 'line', source: ROUTES, filter: ['all', chosen, ['==', ['get', 'level'], 'unknown']],
      layout: { 'line-cap': 'butt' }, paint: { 'line-color': fog.unknown, 'line-width': byZoom(6, 5.5, 14, 12), 'line-dasharray': [0.6, 0.6] },
    },
  ]
  return {
    version: 8,
    glyphs: 'https://tiles.openfreemap.org/fonts/{fontstack}/{range}.pbf',
    sources: {
      base: { type: 'vector', url: 'https://tiles.openfreemap.org/planet' },
      [ROUTES]: { type: 'geojson', data: routeFeatures(content.routes, content.shown) },
      [SEGMENTS]: { type: 'geojson', data: segmentFeatures(content.shown) },
      [FOG]: { type: 'geojson', data: fogFeatures(content.field) },
      ...weatherSources(content.weather),
      [KEEP_CLEAR]: { type: 'geojson', data: content.clear },
    },
    layers: [
      ...base.slice(0, firstLabel),
      ...route,
      ...base.slice(firstLabel),
      {
        id: KEEP_CLEAR, type: 'symbol', source: KEEP_CLEAR,
        layout: { 'text-field': ['get', 'text'], 'text-font': BOLD, 'text-size': 16, 'text-line-height': 1.3, 'text-allow-overlap': true, 'text-anchor': ['get', 'anchor'], 'text-max-width': 30 },
        paint: { 'text-opacity': 0 },
      },
    ],
  }
}
