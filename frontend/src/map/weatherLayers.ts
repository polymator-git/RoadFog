import type { FeatureCollection } from 'geojson'
import type { GeoJSONSource, ImageSource, LayerSpecification, Map as MapLibre, SourceSpecification } from 'maplibre-gl'
import { useEffect } from 'react'
import type { Design } from '../design/tokens'
import type { ForecastClock } from '../lib/forecastClock'
import { corners, coverageEdge, frameAt, picture, type WeatherField, type WeatherFrame, type WeatherKind } from '../lib/weatherField'
import type { MapLayers } from '../state/journeyContext'

// The area forecast on the map. Each kind has two pictures, so the next hour
// fades in over the last one instead of jumping.

const KINDS = ['clouds', 'fog'] as const
const SIDES = ['a', 'b'] as const
const EDGE = 'weather-edge'
const FADE_MS = 450
const EMPTY = 'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='
const NOWHERE = [[0, 1], [1, 1], [1, 0], [0, 0]] as ReturnType<typeof corners>

type Side = (typeof SIDES)[number]
interface Pictures {
  urls: Record<Side, string>
  /** The side on show, or null when there is nothing to show. */
  front: Side | null
}

const NO_EDGE: FeatureCollection = { type: 'FeatureCollection', features: [] }

/** What the weather layers hold now, so that a style rebuild starts from what is on screen. */
export class WeatherContent {
  at = NOWHERE
  pictures: Record<WeatherKind, Pictures> = {
    clouds: { urls: { a: EMPTY, b: EMPTY }, front: null },
    fog: { urls: { a: EMPTY, b: EMPTY }, front: null },
  }
  edge = NO_EDGE

  /** Shows one forecast hour, or nothing, on top of whatever is shown now. */
  show(map: MapLibre, field: WeatherField | null, frame: WeatherFrame | null, layers: MapLayers, { fog }: Design) {
    if (field) this.at = corners(field.source)
    const colors = { clouds: fog.cloud, fog: fog.haze }
    for (const kind of KINDS) {
      const pictures = this.pictures[kind]
      if (!field || !frame || !layers[kind] || !field.has[kind]) pictures.front = null
      else {
        const url = picture(field, frame, kind, colors[kind])
        const back: Side = pictures.front === 'a' ? 'b' : 'a'
        if (pictures.front === null || pictures.urls[pictures.front] !== url) {
          pictures.urls[back] = url
          pictures.front = back
          map.getSource<ImageSource>(id(kind, back))?.updateImage({ url, coordinates: this.at })
        }
      }
      for (const side of SIDES) if (map.getLayer(id(kind, side))) map.setPaintProperty(id(kind, side), 'raster-opacity', opacity(this, layers, kind, side))
    }
    this.edge = field && frame ? edgeOf(field, frame, layers) : NO_EDGE
    map.getSource<GeoJSONSource>(EDGE)?.setData(this.edge)
  }
}

const id = (kind: WeatherKind, side: Side) => `weather-${kind}-${side}`
const opacity = (content: WeatherContent, layers: MapLayers, kind: WeatherKind, side: Side) =>
  layers[kind] && content.pictures[kind].front === side ? 1 : 0

export function weatherSources(content: WeatherContent): Record<string, SourceSpecification> {
  return {
    ...Object.fromEntries(
      KINDS.flatMap((kind) => SIDES.map((side) => [id(kind, side), { type: 'image', url: content.pictures[kind].urls[side], coordinates: content.at }])),
    ),
    [EDGE]: { type: 'geojson', data: content.edge },
  }
}

export function weatherLayers(content: WeatherContent, layers: MapLayers, { colors }: Design): LayerSpecification[] {
  return [
    ...KINDS.flatMap((kind) =>
      SIDES.map((side): LayerSpecification => ({
        id: id(kind, side),
        type: 'raster',
        source: id(kind, side),
        paint: {
          'raster-opacity': opacity(content, layers, kind, side),
          'raster-opacity-transition': { duration: FADE_MS, delay: 0 },
          'raster-fade-duration': 0,
          'raster-resampling': 'linear',
        },
      })),
    ),
    {
      id: EDGE, type: 'line', source: EDGE,
      layout: { visibility: layers.clouds || layers.fog ? 'visible' : 'none' },
      paint: { 'line-color': colors.mapLabel, 'line-width': 1, 'line-opacity': 0.45, 'line-dasharray': [3, 3] },
    },
  ]
}

function edgeOf(field: WeatherField, frame: WeatherFrame, layers: MapLayers): FeatureCollection {
  const kinds = KINDS.filter((kind) => layers[kind])
  const values = frame.values.fog.map((_, i) => kinds.map((kind) => frame.values[kind][i]).find((x) => x !== null) ?? null)
  return {
    type: 'FeatureCollection',
    features: coverageEdge(field.source, values).map((side) => ({
      type: 'Feature' as const,
      properties: {},
      geometry: { type: 'LineString' as const, coordinates: side.map(({ lat, lon }) => [lon, lat]) },
    })),
  }
}

interface Options {
  map: MapLibre | null
  content: WeatherContent
  field: WeatherField | null
  layers: MapLayers
  design: Design
  clock: ForecastClock
  /** Shown while nobody is looking at another time. */
  departure: number | null
}

/** Keeps the weather layers at the forecast hour being looked at. Touches the map only when that hour changes. */
export function useWeatherLayers({ map, content, field, layers, design, clock, departure }: Options) {
  useEffect(() => {
    if (!map) return
    let last: WeatherFrame | null | undefined
    const apply = () => {
      const time = clock.read().time ?? departure
      const frame = field && time !== null ? frameAt(field, time) : null
      if (frame === last) return
      last = frame
      content.show(map, field, frame, layers, design)
    }
    apply()
    const stop = clock.subscribe(apply)
    // Paint the other hours while nothing else is going on, so playback never waits for one.
    const kinds = KINDS.filter((kind) => layers[kind] && field?.has[kind])
    const rest = (field?.frames ?? []).flatMap((frame) => kinds.map((kind) => ({ frame, kind })))
    let timer = 0
    const paintNext = () => {
      const next = rest.shift()
      if (!next || !field) return
      picture(field, next.frame, next.kind, next.kind === 'fog' ? design.fog.haze : design.fog.cloud)
      timer = window.setTimeout(paintNext, 30)
    }
    timer = window.setTimeout(paintNext, 300)
    return () => {
      stop()
      clearTimeout(timer)
    }
  }, [map, content, field, layers, design, clock, departure])
}
