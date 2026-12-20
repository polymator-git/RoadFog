import { useState } from 'react'
import { createHttpClient } from '../api/client'
import { Shell } from '../components/Shell'
import { DesignContext, useSystemDesign } from '../design/useDesign'
import { regionIso, dateOf, clockOf } from '../lib/time'
import { JourneyProvider } from '../state/JourneyProvider'
import { NavigationProvider } from '../state/NavigationProvider'
import { NEW_TRIP, type TripForm } from '../state/journeyContext'

const QUARTER_MS = 15 * 60_000

function newTrip(): TripForm {
  const start = regionIso(Math.ceil(Date.now() / QUARTER_MS) * QUARTER_MS)
  const end = regionIso(Date.parse(start) + 3 * 3_600_000)
  return { ...NEW_TRIP, date: dateOf(start), earliest: clockOf(start), latest: clockOf(end) }
}

export function App() {
  const design = useSystemDesign()
  const [client] = useState(createHttpClient)
  const [trip] = useState(newTrip)
  return (
    <DesignContext value={design}>
      <JourneyProvider client={client} initialForm={trip}>
        <NavigationProvider client={client}>
          <Shell />
        </NavigationProvider>
      </JourneyProvider>
    </DesignContext>
  )
}
