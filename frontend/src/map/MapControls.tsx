import type { Map as MapLibre } from 'maplibre-gl'
import { useEffect, useRef, useState } from 'react'
import { Icon } from '../components/Icon'
import { LEVEL_LABEL, type JourneyView, type RouteView } from '../lib/journey'
import { clockOf, regionIso } from '../lib/time'
import { useMedia, WIDE } from '../lib/useMedia'
import { useForecastTime, useJourney } from '../state/journeyContext'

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

interface ControlsProps {
  map: MapLibre
  /** Null when there is nothing to fit. */
  onFit: (() => void) | null
  moved: boolean
  /** Uncovered height of the map. */
  room: number
}

export function MapControls({ map, onFit, moved, room }: ControlsProps) {
  const { screen, phase, field, layers, setLayers } = useJourney()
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
            <Switch
              label="Fog area"
              note={field ? undefined : 'This forecast only covers the routes'}
              checked={layers.fog && field !== null}
              disabled={!field}
              onChange={(fog) => setLayers({ fog })}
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
  const { field, layers } = useJourney()
  const { time } = useForecastTime()
  const levels = (['none', 'light', 'moderate', 'dense', 'unknown'] as const).filter((level) => route.runs.some((run) => run.level === level))
  const stale = view.forecast?.stale ?? false
  const fog = field && layers.fog
  if (!fog && !stale && !view.synthetic && levels.every((level) => level === 'none')) return null
  return (
    <div className="map-key" data-compact={compact}>
      <p>
        {fog && <i className="map-key-haze" />}
        <b>{view.synthetic ? 'Synthetic fog' : stale ? 'Old fog forecast' : 'Predicted fog'}</b>
        {fog && <span>at {clockOf(time === null ? route.api.departure : regionIso(time))}</span>}
      </p>
      {levels.length > 0 && (
        <ul aria-label="On your route, when you get there">
          {levels.map((level) => (
            <li key={level}>
              <i data-level={level} />
              {LEVEL_LABEL[level]}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
