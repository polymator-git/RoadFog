import type { Map as MapLibre } from 'maplibre-gl'
import { useEffect, useRef, useState } from 'react'
import { Icon } from '../components/Icon'
import { LEVEL_LABEL, type FogLevel, type JourneyView, type RouteView } from '../lib/journey'
import { BANDS } from '../lib/visibility'
import { clockOf, regionIso } from '../lib/time'
import { useMedia, WIDE } from '../lib/useMedia'
import { frameAt } from '../lib/weatherField'
import { useForecastTime, useJourney, type Weather } from '../state/journeyContext'

/** Browsers only offer location on https or localhost. */
const CAN_LOCATE = window.isSecureContext && 'geolocation' in navigator

function Switch({ label, note, checked, disabled, onChange }: { label: string; note?: string; checked: boolean; disabled?: boolean; onChange: (on: boolean) => void }) {
  return (
    <label className="map-switch">
      <span>
        {label}
        {note && <small>{note}</small>}
      </span>
      <input type="checkbox" role="switch" checked={checked} disabled={disabled} onChange={(event) => onChange(event.target.checked)} />
    </label>
  )
}

const PARTLY = 'Blank where unknown'

function fogNote({ status, field }: Weather): string | undefined {
  if (status === 'loading') return 'Loading the area'
  if (!field?.has.fog) return 'Along the routes only'
  return field.source.fog_coverage < 1 ? PARTLY : undefined
}

function cloudNote({ status, field }: Weather): string | undefined {
  if (status === 'loading') return 'Loading'
  if (!field?.has.clouds) return 'No forecast here'
  return field.frames.some((f) => f.values.clouds.includes(null)) ? PARTLY : undefined
}

interface ControlsProps {
  map: MapLibre
  /** Null when there is nothing to fit. */
  onFit: (() => void) | null
  moved: boolean
  /** Uncovered height of the map. */
  room: number
}

export function MapControls({ map, onFit, moved, room }: ControlsProps) {
  const { screen, phase, field, weather, layers, setLayers } = useJourney()
  const [open, setOpen] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  // Phones zoom by pinching, so the map keeps the space.
  const wide = useMedia(WIDE)
  const root = useRef<HTMLDivElement>(null)
  const results = phase === 'done' && (screen === 'trip' || screen === 'playback')

  useEffect(() => {
    if (!open) return
    const onDown = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false)
    }
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setOpen(false)
    }
    window.addEventListener('pointerdown', onDown)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('pointerdown', onDown)
      window.removeEventListener('keydown', onKey)
    }
  }, [open])

  useEffect(() => {
    if (!problem) return
    const timer = setTimeout(() => setProblem(null), 5000)
    return () => clearTimeout(timer)
  }, [problem])

  // While the trip is being filled in, only a strip of map is left; keep it clear.
  if (!results && room < 300) return null

  const locate = () =>
    navigator.geolocation.getCurrentPosition(
      ({ coords }) => map.flyTo({ center: [coords.longitude, coords.latitude], zoom: 12 }),
      () => setProblem('Your location is not available.'),
      { timeout: 10_000 },
    )

  return (
    <>
    {results && (
      <div className="map-top" ref={root}>
        <button type="button" className="map-button" aria-label="Map layers" aria-expanded={open} onClick={() => setOpen(!open)}>
          <Icon name="layers" />
        </button>
        {open && (
          <div className="map-layers" role="group" aria-label="Map layers">
            <Switch label="Fog" note={field ? undefined : fogNote(weather)} checked={layers.fog} onChange={(fog) => setLayers({ fog })} />
            <Switch
              label="Clouds"
              note={field ? 'Not part of the made-up fog' : cloudNote(weather)}
              checked={layers.clouds && !field}
              disabled={field !== null || weather.status === 'failed' || (weather.status === 'ready' && !weather.field?.has.clouds)}
              onChange={(clouds) => setLayers({ clouds })}
            />
            <Switch label="Other routes" checked={layers.others} onChange={(others) => setLayers({ others })} />
          </div>
        )}
      </div>
    )}
    <div className="map-controls">
      {problem && (
        <p className="map-problem" role="alert">
          {problem}
        </p>
      )}
      {wide && room > 330 && (
        <div className="map-zoom">
          <button type="button" className="map-button" aria-label="Zoom in" onClick={() => map.zoomIn()}>
            <Icon name="plus" />
          </button>
          <button type="button" className="map-button" aria-label="Zoom out" onClick={() => map.zoomOut()}>
            <Icon name="minus" />
          </button>
        </div>
      )}
      {!results && CAN_LOCATE && (
        <button type="button" className="map-button" aria-label="Go to my location" onClick={locate}>
          <Icon name="locate" />
        </button>
      )}
      {onFit && (
        <button type="button" className="map-button" data-moved={moved} aria-label={results ? 'Show the whole route' : 'Show both places'} onClick={onFit}>
          <Icon name="frame" />
        </button>
      )}
    </div>
    </>
  )
}

/** Says which time the fog area is for, and what the route's colours mean. */
export function MapKey({ view, route, compact }: { view: JourneyView; route: RouteView; compact: boolean }) {
  const { field, layers, weather } = useJourney()
  const { time } = useForecastTime()
  // On phones the key is one line until it is tapped: the map matters more.
  const wide = useMedia(WIDE)
  const [open, setOpen] = useState(false)
  const onRoute = new Set(route.runs.map((run) => run.level))
  const levels = BANDS.map((b) => b.id as FogLevel).concat(onRoute.has('unknown') ? ['unknown'] : [])
  const stale = view.forecast?.stale ?? false
  const fog = field && layers.fog
  const area = weather.field
  const fogArea = layers.fog && area?.has.fog === true
  const clouds = layers.clouds && area?.has.clouds === true
  const hour = area && frameAt(area, time ?? Date.parse(route.api.departure))
  if (route.runs.length === 0 && !fog && !fogArea && !clouds && !stale && !view.synthetic) return null
  const title = view.synthetic ? 'Simulated fog, not a forecast' : stale ? 'Old fog forecast' : null
  if (!wide && !open) {
    return (
      <button type="button" className="map-key map-key-chip" aria-expanded={false} aria-label="Show what the route colours mean" onClick={() => setOpen(true)}>
        <span>
          {title && <b>{title}</b>}
          <span className="map-key-bands">
            {levels
              .filter((level) => onRoute.has(level))
              .map((level) => (
                <span key={level}>
                  <i data-level={level} />
                  {LEVEL_LABEL[level]}
                </span>
              ))}
          </span>
        </span>
        <Icon name="down" />
      </button>
    )
  }
  return (
    <div className="map-key" data-compact={compact && wide}>
      {!wide && (
        <button type="button" className="map-key-close" aria-label="Hide what the route colours mean" onClick={() => setOpen(false)}>
          <Icon name="close" />
        </button>
      )}
      <p>
        {fog && <i className="map-key-haze" />}
        <b>{title ?? 'Predicted visibility'}</b>
        {fog && <span>at {clockOf(time === null ? route.api.departure : regionIso(time))}</span>}
      </p>
      {levels.length > 0 && (
        <ul aria-label="Visibility on your route when you get there; bands on this route are in bold">
          {levels.map((level) => (
            <li key={level} data-on-route={onRoute.has(level)}>
              <i data-level={level} />
              <b>{LEVEL_LABEL[level]}</b>
              <small>{BANDS.find((b) => b.id === level)?.range ?? 'not known'}</small>
            </li>
          ))}
        </ul>
      )}
      {area && (fogArea || clouds) && (
        <div className="map-key-area">
          <p>
            {fogArea && <span><i className="map-key-haze" /> Fog</span>}
            {clouds && <span><i className="map-key-cloud" /> Clouds</span>}
            <span>{hour ? `forecast for ${clockOf(regionIso(hour.time))}` : 'no forecast for this time'}</span>
          </p>
          <small data-stale={area.source.stale}>
            {area.source.provider === 'open-meteo' ? 'Open-Meteo' : area.source.provider}
            {area.source.retrieved_at && `, ${area.source.stale ? 'old, from' : 'loaded'} ${clockOf(regionIso(Date.parse(area.source.retrieved_at)))}`}
          </small>
        </div>
      )}
    </div>
  )
}
