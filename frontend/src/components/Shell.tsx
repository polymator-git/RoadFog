import { useCallback, useLayoutEffect, useRef, useState, type CSSProperties, type ReactNode } from 'react'
import { useMedia, WIDE } from '../lib/useMedia'
import { MapView, type Insets } from '../map/MapView'
import { useJourney } from '../state/journeyContext'
import { BottomSheet } from './BottomSheet'
import { ForecastPlayer } from './ForecastPlayer'
import { DirectionsHead, MapTop, RouteActions } from './Directions'
import { Navigate } from './Navigate'
import { FindRoutes } from './PlanForm'
import { SearchScreen } from './SearchScreen'
import { Status } from './Status'
import { Details, Home, Plan, Summary } from './TripSections'
import './shell.css'
import './overrides.css'

const PANEL = { width: 408, gap: 16 }

/** Fades a step's content in while the sheet resizes around it. */
const Step = ({ name, children }: { name: string; children: ReactNode }) => (
  <div key={name} className="step">
    {children}
  </div>
)

export function Shell() {
  const wide = useMedia(WIDE)
  return wide ? <WideShell /> : <PhoneShell />
}

function PhoneShell() {
  const { screen, phase, snap, setSnap, back } = useJourney()
  const [sheet, setSheet] = useState(0)
  const onHeight = useCallback((height: number) => setSheet(height), [])
  const done = phase === 'done'
  const results = screen === 'trip' && done
  const withTop = screen !== 'playback' && screen !== 'pick' && screen !== 'navigate'
  const top = !withTop ? 8 : screen === 'trip' || screen === 'plan' ? 114 : 72
  const insets: Insets = { top, right: 0, bottom: screen === 'pick' ? 150 : sheet, left: 0 }

  const content = {
    home: <Home />,
    search: <Home />,
    pick: null,
    plan: <Plan />,
    trip: done ? <Details /> : <Status />,
    playback: <ForecastPlayer onClose={back} />,
    navigate: <Navigate />,
  }[screen]
  const step = screen === 'search' ? 'home' : screen === 'trip' ? phase : screen

  return (
    <div className="shell" data-screen={screen}>
      <div className="shell-stage" inert={screen === 'search'}>
        <MapView insets={insets} />
        {withTop && <MapTop />}
        {screen !== 'pick' && (
          <BottomSheet
            label={results ? 'Routes' : screen === 'plan' ? 'Plan your drive' : screen === 'navigate' ? 'Navigation' : 'Trip'}
            mode={results ? 'snap' : 'fit'}
            snap={snap ?? 'peek'}
            onSnap={setSnap}
            onHeight={onHeight}
            topGap={10}
            header={
              screen === 'plan' || screen === 'trip' ? (
                <>
                  <DirectionsHead />
                  {results && (
                    <Step key="summary" name="summary">
                      <Summary />
                    </Step>
                  )}
                </>
              ) : undefined
            }
            footer={screen === 'plan' ? <FindRoutes /> : results ? <RouteActions /> : undefined}
          >
            <Step key={step} name={step}>
              {content}
            </Step>
          </BottomSheet>
        )}
      </div>
      {screen === 'search' && (
        <div className="shell-search" role="dialog" aria-label="Search for a place">
          <SearchScreen />
        </div>
      )}
    </div>
  )
}

function WideShell() {
  const { screen, phase, back } = useJourney()
  const stage = useRef<HTMLDivElement>(null)
  const dock = useRef<HTMLDivElement>(null)
  const [dockHeight, setDockHeight] = useState(0)
  const results = phase === 'done' && (screen === 'trip' || screen === 'playback')
  const docked = results && screen === 'playback'

  useLayoutEffect(() => {
    const element = dock.current
    if (!element) return
    const observer = new ResizeObserver(() => {
      const height = docked ? element.offsetHeight + PANEL.gap : 0
      stage.current?.style.setProperty('--sheet', `${height}px`)
      setDockHeight(height)
    })
    observer.observe(element)
    return () => observer.disconnect()
  }, [docked])

  const insets: Insets = { top: 0, bottom: dockHeight, left: PANEL.width + PANEL.gap, right: 0 }
  const step = results ? 'results' : screen === 'trip' ? phase : screen

  return (
    <div ref={stage} className="shell shell-wide" data-screen={screen} style={{ '--panel': `${PANEL.width}px` } as CSSProperties}>
      <MapView insets={insets} />
      {screen !== 'pick' && (
        <aside className="panel" aria-label="Trip">
          {screen !== 'search' && (
            <>
              <MapTop />
              {screen !== 'home' && <DirectionsHead />}
            </>
          )}
          <Step key={step} name={step}>
            {screen === 'search' ? (
              <SearchScreen />
            ) : (
              <div className="panel-body">
                {screen === 'navigate' ? (
                  <Navigate />
                ) : results ? (
                  <>
                    <div className="panel-summary">
                      <Summary />
                      <RouteActions />
                    </div>
                    <Details />
                  </>
                ) : screen === 'plan' ? (
                  <>
                    <Plan />
                    <div className="panel-go">
                      <FindRoutes />
                    </div>
                  </>
                ) : screen === 'trip' ? (
                  <Status />
                ) : (
                  <Home />
                )}
              </div>
            )}
          </Step>
        </aside>
      )}
      <div ref={dock} className="dock" hidden={!docked}>
        {docked && <ForecastPlayer onClose={back} />}
      </div>
    </div>
  )
}
