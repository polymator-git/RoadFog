import { createContext, useContext } from 'react'
import type { NavState } from '../lib/navController'
import type { RouteView } from '../lib/journey'

export type NavMode = 'gps' | 'simulated'

export interface Navigation {
  /** Null when not navigating. */
  state: NavState<RouteView> | null
  mode: NavMode | null
  /** Whether this browser can offer real positions at all (it may still be refused). */
  canUseGps: boolean
  start: (mode: NavMode) => void
  stop: () => void
  /** Simulated mode only: drive beside the road, to show a reroute. */
  leaveRoute: (() => void) | null
  /** Simulated mode only: how many times faster than the plan. */
  speedup: number | null
  setSpeedup: ((speedup: number) => void) | null
}

export const NavigationContext = createContext<Navigation | null>(null)

export function useNavigation(): Navigation {
  const value = useContext(NavigationContext)
  if (!value) throw new Error('useNavigation needs a NavigationProvider')
  return value
}
