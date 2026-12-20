import type { FeatureCollection } from 'geojson'
import { LngLatBounds, Map as MapLibre, Marker, Popup, setWorkerUrl, type GeoJSONSource } from 'maplibre-gl'
import workerUrl from 'maplibre-gl/dist/maplibre-gl-worker.mjs?worker&url'
import 'maplibre-gl/dist/maplibre-gl.css'
import { useEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { Icon } from '../components/Icon'
import { useDesign } from '../design/useDesign'
import { exposureChange, isLittle } from '../lib/describe'
import { nameOf } from '../lib/geocode'
import { LEVEL_LABEL, type JourneyView, type RouteView } from '../lib/journey'
import { conditionAt } from '../lib/playback'
import { clockOf, duration, shortDuration } from '../lib/time'
import { useMedia, WIDE } from '../lib/useMedia'
import { useForecastTime, useJourney } from '../state/journeyContext'
import { useNavigation } from '../state/navigationContext'
import type { Fix } from '../lib/positionSource'
import '../components/navigate.css'
import { LABEL, placeLabels, type Box, type LabelSpot } from './labels'
import { MapControls, MapKey } from './MapControls'
import { segmentInfo } from '../lib/fogProfile'
import { buildMapStyle, FOG, FOG_LAYER, fogFeatures, fogFilter, KEEP_CLEAR, ROUTE_HIT_LAYER, routeFeatures, ROUTES, SEGMENT_HIT_LAYER, SEGMENTS, segmentFeatures, type MapContent } from './mapStyle'
import type { Insets } from './MapView'
import { useWeatherLayers, WeatherContent } from './weatherLayers'
import './map.css'

setWorkerUrl(workerUrl)

interface PinProps {
  map: MapLibre
  at: [number, number]
  anchor?: 'center' | 'bottom' | 'bottom-left' | 'bottom-right'
  order?: number
  children: ReactNode
}

/** A React node pinned to a [lat, lon]. */
function Pin({ map, at: [lat, lon], anchor = 'center', order = 1, children }: PinProps) {
  const [element] = useState(() => document.createElement('div'))
  const marker = useRef<Marker | null>(null)
  const first = useRef<[number, number]>([lon, lat])
  useEffect(() => {
    const pin = new Marker({ element, anchor }).setLngLat(first.current).addTo(map)
    marker.current = pin
    // MapLibre labels every marker "Map marker"; the content speaks for itself.
    const root = pin.getElement()
    root.style.zIndex = String(order)
    root.removeAttribute('aria-label')
    root.removeAttribute('role')
    return () => {
      pin.remove()
    }
  }, [map, element, anchor, order])
  useEffect(() => {
    first.current = [lon, lat]
    marker.current?.setLngLat([lon, lat])
  }, [lat, lon])
  return createPortal(children, element)
}

/** The vehicle at the time being looked at. Alone in following the clock, so playback re-renders little. */
function Vehicle({ map, route }: { map: MapLibre; route: RouteView }) {
  const { view } = useJourney()
  const { time } = useForecastTime()
  if (time === null) return null
  const seconds = (time - Date.parse(route.api.departure)) / 1000
  const { moment, level } = conditionAt(route, view?.forecast, time)
  if (!moment) return null
  const waiting = seconds < 0
  const arrived = seconds >= route.api.drive_s
  return (
    <Pin map={map} at={moment.point} order={6}>
      <span className="map-vehicle" data-waiting={waiting}>
        <span className="map-vehicle-label">
          {waiting ? `Leaves ${clockOf(route.api.departure)}` : arrived ? `Arrived ${clockOf(route.api.arrival)}` : clockOf(moment.clock)}
          {!waiting && !arrived && level !== 'clear' && <i data-level={level}>{LEVEL_LABEL[level]}</i>}
        </span>
        <span className="map-vehicle-dot" />
      </span>
    </Pin>
  )
}

/** Metres per screen pixel at a latitude and zoom (512 px tiles). */
const metresPerPixel = (lat: number, zoom: number) => (40_075_016.686 * Math.cos((lat * Math.PI) / 180)) / (512 * 2 ** zoom)

/** Where navigation has the vehicle: real GPS or, clearly marked, a simulated position. */
function NavMarker({ map, fix }: { map: MapLibre; fix: Fix }) {
  const [zoom, setZoom] = useState(() => map.getZoom())
  useEffect(() => {
    const onZoom = () => setZoom(map.getZoom())
    map.on('zoom', onZoom)
    return () => {
      map.off('zoom', onZoom)
    }
  }, [map])
  const radius = fix.accuracyM ? Math.min(400, fix.accuracyM / metresPerPixel(fix.lat, zoom)) : 0
  return (
    <Pin map={map} at={[fix.lat, fix.lon]} order={7}>
      <span className="nav-position" data-simulated={fix.simulated} aria-label={fix.simulated ? 'Simulated position' : 'Your position'}>
        {radius > 10 && <span className="nav-accuracy" style={{ width: radius * 2, height: radius * 2 }} />}
        {fix.headingDeg !== null && (
          <span className="nav-heading" style={{ rotate: `${fix.headingDeg}deg` }}>
            <i className="nav-arrow" />
          </span>
        )}
        <span className="nav-dot" />
        {fix.simulated && <span className="nav-tag">SIMULATED</span>}
      </span>
    </Pin>
  )
}

/** A route's time on the route itself; the sheet says the rest. */
function RouteLabel({ route, view, selected, side }: { route: RouteView; view: JourneyView; selected: boolean; side: 'left' | 'right' }) {
  const { select } = useJourney()
  const best = view.routes.find((r) => r.id === view.recommendedId)
  const change = best && best !== route ? exposureChange(route.api.exposure.value, best.api.exposure.value, view) : null
  const { value } = route.api.exposure
  // One mark, on one route: the road with the least fog, when there is a difference.
  const clearest = view.routes.length > 1 && route.api.roles.includes('lowest_exposure')
  const note =
    route.title !== 'Alternative' || value === null || !best
      ? route.title
      : change
        ? change.lower ? 'Less fog' : 'More fog'
        : isLittle(value, view) ? 'Little fog' : 'Similar fog'
  return (
    <button
      type="button"
      className="map-label"
      data-side={side}
      aria-pressed={selected}
      aria-label={`${route.title} route, ${duration(route.api.drive_s)}, ${route.name}${note === route.title ? '' : `, ${note.toLowerCase()}`}`}
      style={{ width: LABEL.width, height: LABEL.height }}
      onClick={() => select(route.id)}
    >
      <span>
        {shortDuration(route.api.drive_s)}
        {clearest && <Icon name="clear" />}
      </span>
    </button>
  )
}

const NO_ROUTES: RouteView[] = []
const START_VIEW = { center: [76.9, 29.75] as [number, number], zoom: 6.7 }
const toLngLat = (at: [number, number]): [number, number] => [at[1], at[0]]

/** Built as DOM, never HTML, so names from the map data cannot inject markup. */
function popupContent(info: NonNullable<ReturnType<typeof segmentInfo>>): HTMLElement {
  const root = document.createElement('div')
  const title = root.appendChild(document.createElement('p'))
  title.className = 'segment-popup-title'
  title.dataset.level = info.level
  title.appendChild(document.createElement('i'))
  title.append(info.title)
  const list = root.appendChild(document.createElement('dl'))
  for (const [term, value] of info.rows) {
    const row = list.appendChild(document.createElement('div'))
    row.appendChild(document.createElement('dt')).textContent = term
    row.appendChild(document.createElement('dd')).textContent = value
  }
  return root
}

export default function RouteMap({ insets }: { insets: Insets }) {
  const design = useDesign()
  const { screen, view, selected, shown, selectedId, select, form, phase, field, layers, weather, clock, target, setPlace, back } = useJourney()
  const navigation = useNavigation()
  const navRoute = screen === 'navigate' ? (navigation.state?.route ?? null) : null
  const navFix = screen === 'navigate' ? (navigation.state?.fix ?? null) : null
  const navRoutes = useMemo(() => (navRoute ? [navRoute] : null), [navRoute])
  const host = useRef<HTMLDivElement>(null)
  const [map, setMap] = useState<MapLibre | null>(null)
  const [supported] = useState(() => document.createElement('canvas').getContext('webgl2') !== null)
  const [height, setHeight] = useState(0)
  const [moved, setMoved] = useState(false)
  const [spots, setSpots] = useState<LabelSpot[]>([])
  const wide = useMedia(WIDE)
  const picking = screen === 'pick'
  const navigating = navRoutes !== null
  const onTrip = screen === 'trip' || screen === 'playback' || navigating
  const showing = onTrip && phase === 'done'
  const routes = navRoutes ?? (showing && view ? view.routes : NO_ROUTES)
  const drawn = navRoute ?? (showing ? shown : null)
  const fog = showing ? field : null
  const area = showing ? weather.field : null
  /** Until there is an area forecast, fog is known on the routes only. */
  const roadsOnly = showing && !field && !area?.has.fog

  const { origin, destination } = form
  const start = routes[0]?.line[0] ?? (origin && ([origin.lat, origin.lon] as [number, number]))
  const finish = routes[0]?.line.at(-1) ?? (destination && ([destination.lat, destination.lon] as [number, number]))

  const departure = drawn ? Date.parse(drawn.api.departure) : null
  const [skies] = useState(() => new WeatherContent())
  /** Updated by the effects below, so a style rebuild always starts from what is on screen. */
  const content = useRef<MapContent>({ routes: [], shown: null, field: null, time: null, layers, weather: skies, roadsOnly: false, clear: { type: 'FeatureCollection', features: [] } })
  const firstStyle = useRef(design)

  useEffect(() => {
    if (!host.current || !supported) return
    const instance = new MapLibre({
        container: host.current,
        style: buildMapStyle(firstStyle.current, content.current),
        ...START_VIEW,
        minZoom: 4,
        maxZoom: 17,
        dragRotate: false,
        pitchWithRotate: false,
        attributionControl: { compact: true },
    })
    instance.touchZoomRotate.disableRotation()
    instance.keyboard.disableRotation()
    instance.on('movestart', (event) => {
      if ('originalEvent' in event && event.originalEvent) setMoved(true)
    })
    instance.once('load', () => {
      // Small maps start with the credits folded behind their button.
      if (instance.getContainer().clientWidth < 640) {
        instance.getContainer().querySelector('.maplibregl-ctrl-attrib')?.classList.remove('maplibregl-compact-show')
      }
      setMap(instance)
    })
    const observer = new ResizeObserver(([entry]) => {
      instance.resize()
      setHeight(entry.contentRect.height)
    })
    observer.observe(host.current)
    return () => {
      observer.disconnect()
      instance.remove()
      setMap(null)
    }
  }, [supported])

  // The style only changes with the design or the layers. Routes, fog and time
  // go straight to their own sources, so nothing else is recomputed.
  useEffect(() => {
    Object.assign(content.current, { layers, roadsOnly })
    map?.setStyle(buildMapStyle(design, content.current), { diff: true })
  }, [map, design, layers, roadsOnly])

  useWeatherLayers({ map, content: skies, field: area, layers, design, clock, departure })

  useEffect(() => {
    Object.assign(content.current, { routes, shown: drawn })
    map?.getSource<GeoJSONSource>(ROUTES)?.setData(routeFeatures(routes, drawn))
    map?.getSource<GeoJSONSource>(SEGMENTS)?.setData(segmentFeatures(drawn))
  }, [map, routes, drawn])

  useEffect(() => {
    content.current.field = fog
    map?.getSource<GeoJSONSource>(FOG)?.setData(fogFeatures(fog))
  }, [map, fog])

  useEffect(() => {
    if (!map) return
    const times = [...new Set((fog?.discs ?? []).flatMap((d) => [d.start, d.end]))].sort((a, b) => a - b)
    let step = -2
    const apply = () => {
      const time = clock.read().time ?? departure
      // The field changes only at these moments; in between there is nothing to redraw.
      const now = time === null ? -1 : times.filter((t) => t <= time).length
      if (now === step) return
      step = now
      content.current.time = time
      if (map.getLayer(FOG_LAYER)) map.setFilter(FOG_LAYER, fogFilter(time))
    }
    apply()
    return clock.subscribe(apply)
  }, [map, fog, departure, clock])

  useEffect(() => {
    if (!map || picking) return
    const at = (event: { point: { x: number; y: number } }) => {
      if (!map.getLayer(ROUTE_HIT_LAYER)) return undefined
      const hits = map.queryRenderedFeatures([event.point.x, event.point.y], { layers: [ROUTE_HIT_LAYER] })
      // Where routes share the road, a tap moves on to one that is not selected yet.
      return hits.find((hit) => hit.properties.route !== selectedId) ?? hits[0]
    }
    let popup: Popup | null = null
    const onClick = (event: { point: { x: number; y: number }; lngLat: { lng: number; lat: number }; originalEvent: MouseEvent }) => {
      if ((event.originalEvent.target as Element).closest('.map-label')) return
      const hit = at(event)
      if (hit && hit.properties.route !== selectedId) {
        select(String(hit.properties.route))
        return
      }
      // On the selected route: what is forecast on that segment, at the time it is driven.
      const segment = drawn && map.getLayer(SEGMENT_HIT_LAYER)
        ? map.queryRenderedFeatures([event.point.x, event.point.y], { layers: [SEGMENT_HIT_LAYER] })[0]
        : undefined
      const info = segment && drawn ? segmentInfo(drawn.api, Number(segment.properties.i)) : null
      popup?.remove()
      if (!info) return
      popup = new Popup({ closeButton: true, maxWidth: '280px', className: 'segment-popup' })
        .setLngLat(event.lngLat)
        .setDOMContent(popupContent(info))
        .addTo(map)
    }
    const onMove = (event: { point: { x: number; y: number } }) => {
      const onSegment = drawn && map.getLayer(SEGMENT_HIT_LAYER) && map.queryRenderedFeatures([event.point.x, event.point.y], { layers: [SEGMENT_HIT_LAYER] }).length > 0
      map.getCanvas().style.cursor = at(event) || onSegment ? 'pointer' : ''
    }
    map.on('click', onClick)
    map.on('mousemove', onMove)
    return () => {
      popup?.remove()
      map.off('click', onClick)
      map.off('mousemove', onMove)
      map.getCanvas().style.cursor = ''
    }
  }, [map, picking, select, selectedId, drawn])

  // --- camera ---

  const bounds = useMemo(() => {
    const box = new LngLatBounds()
    for (const route of routes) for (const at of route.line) box.extend(toLngLat(at))
    if (routes.length === 0) for (const place of [origin, destination]) if (place) box.extend([place.lon, place.lat])
    return box.isEmpty() ? null : box
  }, [routes, origin, destination])

  const { top, right, bottom, left } = insets
  const fit = useRef<(animate: boolean) => void>(() => undefined)
  useEffect(() => {
    fit.current = (animate) => {
      if (!map || !bounds) return
      const { clientWidth: w, clientHeight: h } = map.getContainer()
      // Under a fully open sheet there is no window worth fitting into.
      if (h - top - bottom < 130 || w - left - right < 130) return
      const tall = h - top - bottom > 320
      map.fitBounds(bounds, {
        padding: { top: top + (tall ? 52 : 40), bottom: bottom + (tall && showing ? 84 : showing ? 78 : 36), left: left + 40, right: right + 40 },
        maxZoom: 12.5,
        duration: animate && !matchMedia('(prefers-reduced-motion: reduce)').matches ? 700 : 0,
      })
    }
  }, [map, bounds, showing, top, right, bottom, left])

  const lastBounds = useRef<LngLatBounds | null>(null)
  useEffect(() => {
    if (!map || picking || navigating) return
    const changed = lastBounds.current !== bounds
    if (!changed && moved) return
    fit.current(true)
    lastBounds.current = bounds
    if (changed && moved) setMoved(false)
  }, [map, bounds, moved, picking, navigating, top, right, bottom, left])

  // Navigating: the camera follows the vehicle until the map is moved by hand.
  const follow = useRef<(animate: boolean) => void>(() => undefined)
  useEffect(() => {
    follow.current = (animate) => {
      if (!map || !navFix) return
      // Keep the vehicle in the middle of the part of the map not under the sheet.
      map.easeTo({
        center: [navFix.lon, navFix.lat],
        zoom: Math.max(map.getZoom(), 14),
        offset: [(left - right) / 2, (top - bottom) / 2],
        duration: animate && !matchMedia('(prefers-reduced-motion: reduce)').matches ? 600 : 0,
      })
    }
  }, [map, navFix, top, right, bottom, left])
  useEffect(() => {
    if (navigating && !moved) follow.current(true)
  }, [navigating, moved, navFix])

  useEffect(() => {
    if (!map || moved || navigating) return
    const refit = () => fit.current(false)
    map.on('resize', refit)
    return () => {
      map.off('resize', refit)
    }
  }, [map, moved, navigating])

  // --- labels ---

  useEffect(() => {
    if (!map) return
    const place = () => {
      const { clientWidth: w, clientHeight: h } = map.getContainer()
      const project = (lat: number, lon: number) => map.project([lon, lat])
      const around = (at: [number, number] | null | undefined, up: number, down: number): Box[] => {
        if (!at) return []
        const { x, y } = project(at[0], at[1])
        return [{ left: x - 20, right: x + 20, top: y - up, bottom: y + down }]
      }
      const next =
        routes.length > 0
          ? placeLabels({
              routes: layers.others ? routes : routes.filter((r) => r.id === selectedId),
              selectedId,
              project,
              view: { left: left + 8, top: top + 8, right: w - right - 64, bottom: h - bottom - 12 },
              taken: [...around(start, 16, 16), ...around(finish, 46, 6), { left, right: left + 250, top: h - bottom - (wide && h - top - bottom >= 320 ? 210 : 84), bottom: h - bottom }],
            })
          : []
      setSpots(next)
      const blocked = (at: [number, number], text: string, anchor: string) => ({
        type: 'Feature' as const,
        properties: { text, anchor },
        geometry: { type: 'Point' as const, coordinates: toLngLat(at) },
      })
      const clear: FeatureCollection = {
        type: 'FeatureCollection',
        features: [
          ...next.map((spot) => blocked(spot.at, 'XXXXXXXX\nXXXXXXXX', spot.side === 'right' ? 'bottom-left' : 'bottom-right')),
          ...(start ? [blocked(start, 'XX', 'center')] : []),
          ...(finish ? [blocked(finish, 'XXX\nXXX', 'bottom')] : []),
        ],
      }
      content.current.clear = clear
      map.getSource<GeoJSONSource>(KEEP_CLEAR)?.setData(clear)
    }
    place()
    map.on('moveend', place)
    return () => {
      map.off('moveend', place)
    }
    // `start` and `finish` follow from the routes and the form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map, routes, layers.others, selectedId, wide, start?.[0], start?.[1], finish?.[0], finish?.[1], top, right, bottom, left])

  // --- choosing a point ---

  const [naming, setNaming] = useState(false)
  const confirmPick = async () => {
    if (!map) return
    const { clientWidth: w, clientHeight: h } = map.getContainer()
    const at = map.unproject([w / 2, h / 2])
    setNaming(true)
    const place = await nameOf({ lat: at.lat, lon: at.lng })
    setNaming(false)
    setPlace(target, place)
  }
  useEffect(() => {
    if (!map || !picking) return
    const place = form[target]
    if (place) map.easeTo({ center: [place.lon, place.lat], zoom: Math.max(map.getZoom(), 11), duration: 500 })
    // Only on entering the step: afterwards the user moves the map.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [map, picking, target])

  const style = { '--map-top': `${top}px`, '--map-right': `${right}px`, '--map-left': `${left}px` } as CSSProperties
  return (
    <div className="map" style={style} data-picking={picking}>
      <div ref={host} className="map-canvas" role="application" aria-label={picking ? 'Map. Move it to put the pin where you want.' : 'Map of the routes'} />
      {!supported && <p className="map-failed">The map needs WebGL, which this browser has turned off. Routes and forecasts still work.</p>}
      {map && (
        <>
          {showing &&
            screen === 'trip' &&
            view &&
            spots.map((spot) => {
              const route = routes.find((r) => r.id === spot.id)
              if (!route) return null
              const active = route.id === selectedId
              return (
                <Pin key={`${spot.id}${spot.side}`} map={map} at={spot.at} anchor={spot.side === 'right' ? 'bottom-left' : 'bottom-right'} order={active ? 3 : 2}>
                  <RouteLabel route={active && shown ? shown : route} view={view} selected={active} side={spot.side} />
                </Pin>
              )
            })}
          {start && !picking && (
            <Pin map={map} at={start} order={4}>
              <span className="map-start" />
            </Pin>
          )}
          {finish && !picking && (
            <Pin map={map} at={finish} anchor="bottom" order={5}>
              <Icon name="destination" className="map-finish" />
            </Pin>
          )}
          {selected && drawn && !navigating && <Vehicle map={map} route={drawn} />}
          {navFix && <NavMarker map={map} fix={navFix} />}
          <MapControls
            map={map}
            onFit={
              navigating
                ? () => {
                    setMoved(false)
                    follow.current(true)
                  }
                : bounds && !picking
                  ? () => {
                      setMoved(false)
                      fit.current(true)
                    }
                  : null
            }
            moved={moved}
            room={height - top - bottom}
          />
          {showing && view && drawn && !navigating && <MapKey view={view} route={drawn} compact={height - top - bottom < 320} />}
        </>
      )}
      {picking && (
        <>
          <Icon name="destination" className="map-finish map-pick-pin" />
          <div className="map-pick">
            <p role="status">
              <b>Move the map to place the pin</b>
              <span>Setting your {target === 'origin' ? 'starting point' : 'destination'}</span>
            </p>
            <div>
              <button type="button" className="second-button" onClick={back}>
                Cancel
              </button>
              <button type="button" className="main-button" disabled={!map || naming} onClick={() => void confirmPick()}>
                {naming ? 'Finding the place…' : 'Use this point'}
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  )
}
