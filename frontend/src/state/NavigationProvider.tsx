import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import type { RoutingClient } from '../api/client'
import type { OptimizeResponse } from '../api/types'
import { buildJourney, type RouteView } from '../lib/journey'
import { NavigationController, type NavState } from '../lib/navController'
import { gpsSource, SimulatedDrive } from '../lib/positionSource'
import { buildRequest, useJourney } from './journeyContext'
import { NavigationContext, type Navigation, type NavMode } from './navigationContext'

const CAN_USE_GPS = typeof navigator !== 'undefined' && 'geolocation' in navigator && globalThis.isSecureContext === true

/** The recommended route of a new plan, drawn like any other. */
function recommendedOf(plan: OptimizeResponse): RouteView | null {
  if (plan.status !== 'ok') return null
  const view = buildJourney(plan, null)
  return view.routes.find((r) => r.id === view.recommendedId) ?? view.routes[0] ?? null
}

/** Keeps the screen on while navigating, where the browser allows it. */
function useWakeLock(on: boolean) {
  useEffect(() => {
    if (!on || !('wakeLock' in navigator)) return
    let lock: WakeLockSentinel | null = null
    let ended = false
    const take = () =>
      navigator.wakeLock.request('screen').then(
        (l) => {
          if (ended) void l.release()
          else lock = l
        },
        () => undefined,
      )
    void take()
    // The lock lapses when the page is hidden; take it again on return.
    const onVisible = () => {
      if (document.visibilityState === 'visible') void take()
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      ended = true
      document.removeEventListener('visibilitychange', onVisible)
      void lock?.release()
    }
  }, [on])
}

export function NavigationProvider({ client, children }: { client: RoutingClient; children: ReactNode }) {
  const { screen, selected, trip, go } = useJourney()
  const [state, setState] = useState<NavState<RouteView> | null>(null)
  const [mode, setMode] = useState<NavMode | null>(null)
  const [speedup, setSpeedupState] = useState(20)
  const controller = useRef<NavigationController<RouteView> | null>(null)
  const drive = useRef<SimulatedDrive | null>(null)

  const end = useCallback(() => {
    controller.current?.stop()
    controller.current = null
    drive.current = null
  }, [])

  const start = useCallback(
    (wanted: NavMode) => {
      if (!selected || !client.navigation) return
      end()
      const simulated = wanted === 'simulated' ? new SimulatedDrive(selected, { speedup }) : null
      drive.current = simulated
      const next = new NavigationController<RouteView>({
        api: client.navigation,
        source: simulated ?? gpsSource(),
        request: buildRequest(trip, selected.api.departure),
        route: selected,
        routeOf: (plan) => {
          const route = recommendedOf(plan)
          if (route) drive.current?.follow(route)
          return route
        },
        onState: setState,
      })
      controller.current = next
      setMode(wanted)
      next.start()
      go('navigate')
    },
    [client, selected, trip, speedup, end, go],
  )

  // Leaving the screen, by Stop or the back button, ends the trip.
  useEffect(() => {
    if (screen !== 'navigate' && controller.current) {
      end()
      setState(null)
      setMode(null)
    }
  }, [screen, end])
  useEffect(() => end, [end])

  const active = state !== null && !['stopped', 'arrived', 'denied', 'no_location'].includes(state.status)
  useWakeLock(active)

  const value = useMemo<Navigation>(
    () => ({
      state,
      mode,
      canUseGps: CAN_USE_GPS && Boolean(client.navigation),
      start,
      stop: () => controller.current?.stop(),
      leaveRoute: mode === 'simulated' ? () => drive.current?.leaveRoute(400) : null,
      speedup: mode === 'simulated' ? speedup : null,
      setSpeedup:
        mode === 'simulated'
          ? (next) => {
              setSpeedupState(next)
              if (drive.current) drive.current.speedup = next
            }
          : null,
    }),
    [state, mode, client, start, speedup],
  )
  return <NavigationContext value={value}>{children}</NavigationContext>
}
