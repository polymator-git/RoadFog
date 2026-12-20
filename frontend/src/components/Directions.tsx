import { useState } from 'react'
import { tripTitle } from '../lib/describe'
import { clockOf, clockSince, distance, duration } from '../lib/time'
import { useJourney, type PickTarget } from '../state/journeyContext'
import { useNavigation } from '../state/navigationContext'
import { Icon } from './Icon'
import './directions.css'

// Where from and to stays above the map and the answer stays in the sheet, from the first step to the result.

function SearchPill() {
  const { go } = useJourney()
  return (
    <button type="button" className="float-card search-pill" onClick={() => go('search', 'destination')}>
      <Icon name="search" />
      <span>Where to?</span>
    </button>
  )
}

function DirectionsCard() {
  const { screen, form, trip, go, update, replan } = useJourney()
  const planning = screen === 'plan'
  const { origin, destination } = planning ? form : trip
  const end = (target: PickTarget, label: string, empty: string) => {
    const place = target === 'origin' ? origin : destination
    return (
      <button type="button" className="directions-end" data-empty={!place} onClick={() => go('search', target)}>
        {target === 'origin' ? <i /> : <Icon name="pin" />}
        <span className="sr-only">{label}: </span>
        <span>{place?.name ?? empty}</span>
      </button>
    )
  }
  return (
    <div className="float-card directions">
      {end('origin', 'From', 'Starting point')}
      {end('destination', 'To', 'Where to?')}
      <button
        type="button"
        className="icon-button"
        aria-label="Swap start and destination"
        disabled={!origin && !destination}
        onClick={() => (planning ? update : replan)({ origin: destination, destination: origin })}
      >
        <Icon name="swap" />
      </button>
    </div>
  )
}

export function MapTop() {
  const { screen } = useJourney()
  return screen === 'home' || screen === 'search' ? <SearchPill /> : <DirectionsCard />
}

/** Title and the two ways out. */
export function DirectionsHead() {
  const { screen, phase, go, back, cancel } = useJourney()
  const planning = screen === 'plan'
  const close = () => {
    if (planning && phase === 'done') back()
    else if (!planning && phase === 'loading') cancel()
    else go('home')
  }
  return (
    <div className="directions-head">
      <header>
        <h1>{planning ? 'Plan your drive' : 'Drive'}</h1>
        {!planning && (
          <button type="button" className="icon-button tonal" aria-label="Change times and preferences" onClick={() => go('plan')}>
            <Icon name="tune" />
          </button>
        )}
        <button type="button" className="icon-button tonal" aria-label="Close" onClick={close}>
          <Icon name="close" />
        </button>
      </header>
    </div>
  )
}

const CAN_SHARE = 'share' in navigator || (window.isSecureContext && 'clipboard' in navigator)

/** Scrolls only the sheet or panel: scrollIntoView would also move the clipped page behind it. */
function reveal(id: string) {
  const section = document.getElementById(id)
  const body = section?.closest('.sheet-body, .panel-body')
  if (!section || !body) return
  body.scrollTo({ top: body.scrollTop + section.getBoundingClientRect().top - body.getBoundingClientRect().top, behavior: 'smooth' })
}

/** One filled button, then everything else in tonal pills that slide off the edge. */
export function RouteActions() {
  const { screen, trip, selected, view, go, setSnap } = useJourney()
  const navigation = useNavigation()
  const [copied, setCopied] = useState(false)
  if (!selected || !view) return null
  const { departure, arrival, drive_s, length_m } = selected.api
  const open = (id: string) => {
    setSnap('full')
    requestAnimationFrame(() => reveal(id))
  }
  const share = async () => {
    const text = `${tripTitle(trip)} by ${selected.name}: leave ${clockOf(departure)}, arrive ${clockSince(departure, arrival)}. ${duration(drive_s)}, ${distance(length_m)}.${view.synthetic ? ' Synthetic fog data, not a forecast.' : ''}`
    try {
      if ('share' in navigator) await navigator.share({ title: 'FogRoute', text })
      else {
        await (navigator as Navigator).clipboard.writeText(text)
        setCopied(true)
        setTimeout(() => setCopied(false), 2000)
      }
    } catch {
      // Closing the share sheet rejects too; there is nothing to report.
    }
  }
  return (
    <div className="actions">
      {screen !== 'playback' && (
        <button type="button" className="main-button" onClick={() => go('playback')}>
          <Icon name="play" /> Play forecast
        </button>
      )}
      {navigation.canUseGps && (
        <button type="button" className="second-button" onClick={() => navigation.start('gps')}>
          <Icon name="locate" /> Navigate
        </button>
      )}
      <button type="button" className="second-button" onClick={() => navigation.start('simulated')}>
        <Icon name="car" /> Simulate drive
      </button>
      <button type="button" className="second-button" onClick={() => open('departure')}>
        <Icon name="clock" /> Leave {clockOf(departure)}
      </button>
      <button type="button" className="second-button" onClick={() => open('fog-ahead')}>
        <Icon name="fog" /> Fog ahead
      </button>
      {CAN_SHARE && (
        <button type="button" className="second-button" onClick={() => void share()}>
          <Icon name={copied ? 'check' : 'share'} /> <span aria-live="polite">{copied ? 'Copied' : 'Share'}</span>
        </button>
      )}
    </div>
  )
}
