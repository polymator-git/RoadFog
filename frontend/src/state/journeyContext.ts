import { createContext, useContext, useSyncExternalStore } from 'react'
import type { ApiError } from '../api/errors'
import type { OptimizeRequest, OptimizeResponse, ScenarioCatalogue, ScenarioSummary, VehicleMode, VehicleSpec } from '../api/types'
import type { FogField } from '../lib/fogField'
import type { ClockState, ForecastClock } from '../lib/forecastClock'
import type { JourneyView, RouteView } from '../lib/journey'
import type { Place } from '../lib/places'
import type { WeatherField } from '../lib/weatherField'
import { addDays, clockOf, dateOf, regionIso, toRegionIso } from '../lib/time'

export type When = 'now' | 'at' | 'flexible'

export interface TripForm {
  origin: Place | null
  destination: Place | null
  when: When
  date: string
  earliest: string
  latest: string
  /** Index into PRIORITIES. */
  priority: number
  detourMinutes: number
  /** Index into WAITING. */
  waiting: number
  vehicle: VehicleMode
  /** Only sent for buses and trucks; empty means no limit to check. */
  size: Omit<VehicleSpec, 'mode'>
  /** A simulated fog scenario in place of the forecast; null for a real trip. */
  demo: DemoSettings | null
}

export interface DemoSettings {
  scenario: string
  title: string
  /** Replaces the visibility of every fog patch; null keeps the scenario's own. */
  visibilityM: number | null
  /** Fog frozen as it is at departure, as a router reading current conditions only would see it. */
  snapshot: boolean
}

export const DEMO_MODEL = 'demo_scenario'

/** Everything but the places and times, which depend on now. */
export const NEW_TRIP: TripForm = {
  origin: null,
  destination: null,
  when: 'flexible',
  date: '',
  earliest: '',
  latest: '',
  priority: 2,
  detourMinutes: 45,
  waiting: 1,
  vehicle: 'motorcar',
  size: {},
  demo: null,
}

export const PRIORITIES = [
  { time: 1, fog: 0, short: 'Fastest', label: 'Fastest route, whatever the fog' },
  { time: 1, fog: 0.5, short: 'Mostly time', label: 'Mostly time, some weight on fog' },
  { time: 1, fog: 1, short: 'Balanced', label: 'Time and fog weigh the same' },
  { time: 1, fog: 2, short: 'Mostly less fog', label: 'Mostly less fog, some weight on time' },
  { time: 1, fog: 5, short: 'Least fog', label: 'Least fog within your detour limit' },
] as const

export const WAITING = [
  { weight: 1, label: 'Leave early' },
  { weight: 0.4, label: 'Either' },
  { weight: 0.1, label: 'Happy to wait' },
] as const

/** The most routes worth comparing on a phone. */
export const MAX_ROUTES = 3

export const DETOURS = [15, 30, 45, 60, 90, 120] as const
/** The API's own limit. */
const LONGEST_DETOUR = 600

/** The smallest allowance that lets in a road this much longer; null when none can. */
export function detourFor(extraS: number): number | null {
  const minutes = extraS / 60
  const wanted = DETOURS.find((d) => d >= minutes) ?? Math.ceil(minutes / 30) * 30
  return wanted <= LONGEST_DETOUR ? wanted : null
}

export const VEHICLES = [
  { mode: 'motorcar', label: 'Car', icon: 'car' },
  { mode: 'motorcycle', label: 'Bike', icon: 'bike' },
  { mode: 'bus', label: 'Bus', icon: 'bus' },
  { mode: 'hgv', label: 'Truck', icon: 'truck' },
] as const satisfies { mode: VehicleMode; label: string; icon: string }[]

export const hasSize = (mode: VehicleMode) => mode === 'bus' || mode === 'hgv'

export const hasPlaces = (form: TripForm) => form.origin !== null && form.destination !== null

export const isComplete = (form: TripForm) =>
  hasPlaces(form) && (form.when === 'now' || (form.date !== '' && form.earliest !== '' && (form.when === 'at' || form.latest !== '')))

/** "Leave now" becomes a fixed time at the moment of searching, so the trip stays the one that was planned. */
export function settleNow(form: TripForm): TripForm {
  if (form.when !== 'now') return form
  const now = regionIso(Math.ceil(Date.now() / 60_000) * 60_000)
  return { ...form, date: dateOf(now), earliest: clockOf(now) }
}

/** Earliest and latest departure; a latest time before the earliest means the next day. */
export function toRequestWindow(form: TripForm): [string, string] {
  const earliest = toRegionIso(form.date, form.earliest)
  if (form.when !== 'flexible') return [earliest, earliest]
  return [earliest, toRegionIso(form.latest <= form.earliest ? addDays(form.date, 1) : form.date, form.latest)]
}

/** The longest a search may run on the server, and so the length of the progress bar. */
export const TIME_BUDGET_S = 50

export function buildRequest(form: TripForm, departAt?: string): OptimizeRequest {
  if (!form.origin || !form.destination) throw new Error('trip is incomplete')
  const [earliest, end] = toRequestWindow(form)
  const departure = departAt ?? earliest
  const searchWindow = form.when === 'flexible' && !departAt
  const windowMinutes = (Date.parse(end) - Date.parse(departure)) / 60_000
  const step = Math.min(180, Math.max(30, Math.ceil(windowMinutes / 8 / 15) * 15))
  const { time, fog } = PRIORITIES[form.priority]
  return {
    origin: { lat: form.origin.lat, lon: form.origin.lon },
    destination: { lat: form.destination.lat, lon: form.destination.lon },
    departure_time: departure,
    ...(searchWindow ? { latest_departure: end } : {}),
    preferences: {
      time_weight: time,
      distance_weight: 0,
      exposure_weight: fog,
      max_extra_ratio: null,
      max_extra_minutes: form.detourMinutes,
      wait_weight: WAITING[form.waiting].weight,
    },
    vehicle: { mode: form.vehicle, ...(hasSize(form.vehicle) ? form.size : {}) },
    ...(form.demo
      ? { exposure: { model: DEMO_MODEL, scenario: form.demo.scenario, scenario_visibility_m: form.demo.visibilityM, scenario_snapshot: form.demo.snapshot } }
      : {}),
    options: {
      alternatives: MAX_ROUTES - 1,
      max_routes: MAX_ROUTES,
      // Long corridors need a coarse clock and this much time to return more
      // than the fastest route.
      time_budget_s: TIME_BUDGET_S,
      time_resolution_s: 600,
      ...(searchWindow ? { departure_step_minutes: step, departure_refine_minutes: Math.min(60, step) } : {}),
      include_geometry: true,
      include_segments: true,
    },
  }
}

export type PickTarget = 'origin' | 'destination'
/** The steps of planning a trip. Loading, results and failures all happen on `trip`. */
export type Screen = 'home' | 'search' | 'pick' | 'plan' | 'trip' | 'playback' | 'navigate'
export type Snap = 'peek' | 'half' | 'full'

export interface MapLayers {
  fog: boolean
  clouds: boolean
  others: boolean
}

/** The area forecast for the trip on screen. Without one, fog is drawn along the routes only. */
export interface Weather {
  status: 'none' | 'loading' | 'ready' | 'failed'
  field: WeatherField | null
}

export interface JourneyState {
  screen: Screen
  form: TripForm
  /** The trip the results are for; the form may have moved on since. */
  trip: TripForm
  phase: 'idle' | 'loading' | 'done' | 'empty' | 'error'
  pending: { body: OptimizeRequest; keepAnalysis: boolean; startedAt: number; previousTrip: TripForm } | null
  response: OptimizeResponse | null
  field: FogField | null
  /** The last response that searched a departure window; kept while single departures are viewed. */
  analysis: OptimizeResponse | null
  error: ApiError | null
  selectedId: string | null
  /** Which end the search and map-picking steps are filling in. */
  target: PickTarget
  /** Null until the user moves the sheet: results open with it collapsed. */
  snap: Snap | null
  /** In playback, another departure tried on the selected route. */
  tryDeparture: string | null
  layers: MapLayers
}

export interface Journey extends JourneyState {
  clock: ForecastClock
  weather: Weather
  view: JourneyView | null
  selected: RouteView | null
  /** The selected route as drawn: replayed at `tryDeparture` when one is set. */
  shown: RouteView | null
  go: (screen: Screen, target?: PickTarget) => void
  back: () => void
  update: (patch: Partial<TripForm>) => void
  setPlace: (target: PickTarget, place: Place) => void
  search: () => void
  /** Searches the current trip again with something changed, without going back to the form. */
  replan: (patch: Partial<TripForm>) => void
  viewDeparture: (iso: string) => void
  cancel: () => void
  select: (id: string) => void
  setSnap: (snap: Snap) => void
  setTryDeparture: (iso: string | null) => void
  setLayers: (patch: Partial<MapLayers>) => void
  /** The server's simulated fog scenarios; null when the client cannot ask. */
  scenarios: ((signal: AbortSignal) => Promise<ScenarioCatalogue>) | null
  /** Plans a scenario's trip through its simulated fog. */
  startDemo: (scenario: ScenarioSummary, settings?: Partial<Pick<DemoSettings, 'visibilityM' | 'snapshot'>>) => void
}

export const JourneyContext = createContext<Journey | null>(null)

export function useJourney(): Journey {
  const value = useContext(JourneyContext)
  if (!value) throw new Error('useJourney needs a JourneyProvider')
  return value
}

/** Re-renders with the forecast clock, every frame during playback. Keep its users small. */
export function useForecastTime(): ClockState {
  const { clock } = useJourney()
  return useSyncExternalStore(clock.subscribe, clock.read)
}
