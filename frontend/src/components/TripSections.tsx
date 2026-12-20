import { useState } from 'react'
import { verdict } from '../lib/describe'
import { PLACES } from '../lib/places'
import { recentTrips, type RecentTrip } from '../lib/recent'
import { clockOf, clockSince, distance, duration } from '../lib/time'
import { useJourney } from '../state/journeyContext'
import { CostCompare } from './CostCompare'
import { DemoPanel, DemoScenarios } from './Demo'
import { FogProfile } from './FogProfile'
import { FogStrip } from './FogStrip'
import { Icon } from './Icon'
import { Preferences, WhenFields } from './PlanForm'
import { DepartureSection, FogSections, MoreRoutes, RouteDetails, RouteList, WhyThisRoute } from './RouteParts'
import { DataNotice } from './Status'

// What the sheet, or the panel on wide screens, holds at each step. Colour
// carries the order: one filled button, the time in the accent, tonal for the
// rest, and grey for anything that only explains.

function Brand() {
  return (
    <p className="brand">
      <Icon name="stone" /> FogRoute
    </p>
  )
}

const place = (name: string) => PLACES.find((p) => p.name === name)!
const EXAMPLES: RecentTrip[] = [
  { origin: place('Delhi'), destination: place('Chandigarh') },
  { origin: place('Panipat'), destination: place('Karnal') },
]

function QuickTrips() {
  const { update, go } = useJourney()
  const [recent] = useState(recentTrips)
  const trips = recent.length > 0 ? recent : EXAMPLES
  return (
    <div className="quick">
      <h2>{recent.length > 0 ? 'Recent trips' : 'Try a trip'}</h2>
      <ul>
        {trips.map((trip) => (
          <li key={`${trip.origin.name}${trip.destination.name}`}>
            <button
              type="button"
              onClick={() => {
                update({ ...trip, demo: null })
                go('plan')
              }}
            >
              <Icon name={recent.length > 0 ? 'clock' : 'pin'} />
              <span>
                {trip.origin.name} to {trip.destination.name}
              </span>
              <Icon name="right" />
            </button>
          </li>
        ))}
      </ul>
    </div>
  )
}

export function Home() {
  return (
    <div className="home">
      <Brand />
      <QuickTrips />
      <DemoScenarios />
    </div>
  )
}

export function Plan() {
  return (
    <div className="plan">
      <WhenFields />
      <Preferences />
    </div>
  )
}

export function Summary() {
  const { view, selected } = useJourney()
  if (!view || !selected) return null
  const caution = view.synthetic
    ? 'Simulated fog, not a forecast'
    : selected.forecast === 'none'
      ? 'No fog forecast for this trip'
      : view.forecast?.stale
        ? 'Old forecast: a newer one couldn’t be loaded'
        : selected.forecast === 'partial'
          ? 'The forecast covers only part of this trip'
          : null
  return (
    <div className="a-summary">
      <p className="a-time">
        <strong>{duration(selected.api.drive_s)}</strong> ({distance(selected.api.length_m)})
        <span>
          {clockOf(selected.api.departure)} – {clockSince(selected.api.departure, selected.api.arrival)}
        </span>
      </p>
      <p>{verdict(selected, view)}</p>
      {caution && (
        <p className="a-caution">
          <Icon name="alert" /> {caution}
        </p>
      )}
    </div>
  )
}

export function Details() {
  const { view, shown } = useJourney()
  if (!view || !shown) return null
  return (
    <>
      <DemoPanel />
      <section className="block">
        {view.routes.length > 1 ? <h2>Compare routes</h2> : <h2>One route fits</h2>}
        <RouteList />
        <MoreRoutes />
      </section>
      <WhyThisRoute />
      <CostCompare />
      <div id="departure" className="block">
        <DepartureSection />
      </div>
      <section id="fog-ahead" className="block">
        <h2>Fog along the way</h2>
        <FogProfile route={shown.api} />
        <FogStrip route={shown} />
        <FogSections />
      </section>
      <RouteDetails />
      <DataNotice />
    </>
  )
}
