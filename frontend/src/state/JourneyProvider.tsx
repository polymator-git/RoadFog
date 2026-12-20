import { useCallback, useEffect, useMemo, useReducer, useState, type ReactNode } from 'react'
import type { Plan, RoutingClient } from '../api/client'
import { ApiError } from '../api/errors'
import type { OptimizeRequest, OptimizeResponse } from '../api/types'
import { readField, replayRoute } from '../lib/fogField'
import { ForecastClock } from '../lib/forecastClock'
import { buildJourney } from '../lib/journey'
import { PLACES } from '../lib/places'
import { rememberTrip } from '../lib/recent'
import { regionIso } from '../lib/time'
import { areaAround, readWeather } from '../lib/weatherField'
import {
  buildRequest, hasPlaces, isComplete, JourneyContext, settleNow,
  type Journey, type JourneyState, type MapLayers, type PickTarget, type Screen, type Snap, type TripForm, type Weather,
} from './journeyContext'

type Action =
  | { type: 'screen'; screen: Screen; target?: PickTarget }
  | { type: 'update'; patch: Partial<TripForm> }
  | { type: 'request'; body: OptimizeRequest; trip: TripForm; keepAnalysis: boolean }
  | { type: 'answer'; plan: Plan }
  | { type: 'restore'; analysis: OptimizeResponse }
  | { type: 'fail'; error: ApiError }
  | { type: 'cancel' }
  | { type: 'select'; id: string }
  | { type: 'snap'; snap: Snap }
  | { type: 'try'; departure: string | null }
  | { type: 'layers'; patch: Partial<MapLayers> }

const choicesOf = (response: OptimizeResponse) => response.routes.filter((r) => !r.roles.includes('leave_now'))
const usable = (state: JourneyState) => state.response !== null && choicesOf(state.response).length > 0

function reduce(state: JourneyState, action: Action): JourneyState {
  switch (action.type) {
    case 'screen': {
      // The browser's back and forward buttons can ask for a result that is gone.
      const lost =
        (action.screen === 'trip' && state.phase === 'idle') ||
        ((action.screen === 'playback' || action.screen === 'navigate') && state.phase !== 'done')
      const screen = lost ? (hasPlaces(state.form) ? 'plan' : 'home') : action.screen
      return { ...state, screen, target: action.target ?? state.target, tryDeparture: null }
    }
    case 'update':
      return { ...state, form: { ...state.form, ...action.patch } }
    case 'request':
      return {
        ...state,
        phase: 'loading',
        trip: action.trip,
        pending: { body: action.body, keepAnalysis: action.keepAnalysis, startedAt: Date.now(), previousTrip: state.trip },
        error: null,
        tryDeparture: null,
        snap: action.keepAnalysis ? state.snap : null,
      }
    case 'answer': {
      const { response, field } = action.plan
      const choices = choicesOf(response)
      return {
        ...state,
        phase: choices.length > 0 ? 'done' : 'empty',
        pending: null,
        response,
        field: field && readField(field),
        analysis: state.pending?.keepAnalysis ? state.analysis : response.departure_optimisation ? response : null,
        selectedId: response.recommended ?? choices[0]?.id ?? null,
      }
    }
    case 'restore':
      return {
        ...state,
        phase: 'done',
        pending: null,
        error: null,
        tryDeparture: null,
        response: action.analysis,
        selectedId: action.analysis.recommended ?? choicesOf(action.analysis)[0]?.id ?? null,
      }
    case 'fail':
      return { ...state, phase: 'error', pending: null, error: action.error }
    case 'cancel':
      return { ...state, phase: usable(state) ? 'done' : 'idle', trip: state.pending?.previousTrip ?? state.trip, pending: null }
    case 'select':
      return { ...state, selectedId: action.id }
    case 'snap':
      return { ...state, snap: action.snap }
    case 'try':
      return { ...state, tryDeparture: action.departure }
    case 'layers':
      return { ...state, layers: { ...state.layers, ...action.patch } }
  }
}

interface Props {
  client: RoutingClient
  initialForm: TripForm
  children: ReactNode
}

function initialState(form: TripForm): JourneyState {
  return {
    screen: 'home',
    form,
    trip: form,
    phase: 'idle',
    pending: null,
    response: null,
    field: null,
    analysis: null,
    error: null,
    selectedId: null,
    target: 'destination',
    snap: null,
    tryDeparture: null,
    layers: { fog: true, clouds: false, others: true },
  }
}

const HOUR_MS = 3_600_000
const NO_WEATHER: Weather = { status: 'none', field: null }

/** The area forecast around an answer's routes while they are driven. Routes never wait for it. */
function useWeather(client: RoutingClient, response: OptimizeResponse | null): Weather {
  const [known, setKnown] = useState<{ of: OptimizeResponse; weather: Weather } | null>(null)
  // Made-up fog and real clouds do not belong on one map.
  const wanted = response && !response.synthetic_exposure && response.routes.length > 0 ? response : null
  useEffect(() => {
    if (!wanted) return
    const area = areaAround(wanted.routes.map((r) => r.geometry ?? []))
    if (!area) return
    const abort = new AbortController()
    const start = Math.floor(Math.min(...wanted.routes.map((r) => Date.parse(r.departure))) / HOUR_MS) * HOUR_MS
    const end = Math.ceil(Math.max(...wanted.routes.map((r) => Date.parse(r.arrival))) / HOUR_MS) * HOUR_MS
    client.weather(area, regionIso(start), regionIso(end), abort.signal).then(
      (answer) => {
        if (abort.signal.aborted) return
        const field = readWeather(answer)
        setKnown({ of: wanted, weather: field.has.clouds || field.has.fog ? { status: 'ready', field } : { status: 'failed', field: null } })
      },
      () => {
        if (!abort.signal.aborted) setKnown({ of: wanted, weather: { status: 'failed', field: null } })
      },
    )
    return () => abort.abort()
  }, [client, wanted])
  return useMemo(() => (!wanted ? NO_WEATHER : known?.of === wanted ? known.weather : { status: 'loading', field: null }), [wanted, known])
}

interface Entry {
  fogroute: Screen
  depth: number
}
const entryOf = (state: unknown) => ((state as Entry | null)?.fogroute ? (state as Entry) : null)

export function JourneyProvider({ client, initialForm, children }: Props) {
  const [state, dispatch] = useReducer(reduce, initialForm, initialState)
  const [clock] = useState(() => new ForecastClock())
  const { form, pending, response, field, analysis, selectedId, tryDeparture, screen } = state

  const show = useCallback(
    (next: Screen, target?: PickTarget) => {
      clock.set(null)
      dispatch({ type: 'screen', screen: next, target })
    },
    [clock],
  )

  // Each step is a browser history entry, so the phone's back gesture works.
  const go = useCallback(
    (next: Screen, target?: PickTarget) => {
      const now = entryOf(history.state) ?? { fogroute: 'home', depth: 0 }
      if (now.fogroute !== next) {
        // A place just chosen is done with; going back should not reopen it.
        const replace = now.fogroute === 'pick'
        const entry: Entry = { fogroute: next, depth: now.depth + (replace ? 0 : 1) }
        if (replace) history.replaceState(entry, '')
        else history.pushState(entry, '')
      }
      show(next, target)
    },
    [show],
  )
  const back = useCallback(() => {
    if ((entryOf(history.state)?.depth ?? 0) > 0) history.back()
    else show('home')
  }, [show])

  useEffect(() => {
    history.replaceState({ fogroute: 'home', depth: 0 } satisfies Entry, '')
    const onPop = (event: PopStateEvent) => show(entryOf(event.state)?.fogroute ?? 'home')
    window.addEventListener('popstate', onPop)
    return () => window.removeEventListener('popstate', onPop)
  }, [show])

  useEffect(() => {
    if (!pending) return
    const abort = new AbortController()
    client.optimize(pending.body, abort.signal).then(
      (plan) => {
        if (abort.signal.aborted) return
        clock.set(null)
        dispatch({ type: 'answer', plan })
      },
      (error: unknown) => {
        if (abort.signal.aborted) return
        dispatch({
          type: 'fail',
          error: error instanceof ApiError ? error : new ApiError('server', 'Something went wrong while planning.'),
        })
      },
    )
    return () => abort.abort()
  }, [client, clock, pending])

  const { origin, destination } = form
  useEffect(() => {
    if (origin && destination) client.prewarm(origin, destination)
  }, [client, origin, destination])

  const weather = useWeather(client, response)
  const view = useMemo(() => (response ? buildJourney(response, analysis) : null), [response, analysis])
  const selected = useMemo(() => view?.routes.find((r) => r.id === selectedId) ?? null, [view, selectedId])
  const shown = useMemo(
    () =>
      view && selected && field && tryDeparture && tryDeparture !== selected.api.departure
        ? replayRoute(selected, field, tryDeparture, view.levelScale)
        : selected,
    [view, selected, field, tryDeparture],
  )

  const plan = useCallback(
    (wanted: TripForm) => {
      if (!isComplete(wanted)) return
      const trip = settleNow(wanted)
      dispatch({ type: 'request', body: buildRequest(trip), trip, keepAnalysis: false })
      if (trip.origin && trip.destination && !trip.demo) rememberTrip({ origin: trip.origin, destination: trip.destination })
      go('trip')
    },
    [go],
  )

  const journey = useMemo<Journey>(
    () => ({
      ...state,
      clock,
      weather,
      view,
      selected,
      shown,
      go,
      back,
      update: (patch) => dispatch({ type: 'update', patch }),
      setPlace: (target, place) => {
        // A new place is a real trip: the simulation is for its own trip only.
        dispatch({ type: 'update', patch: { [target]: place, demo: null } })
        const other = target === 'origin' ? 'destination' : 'origin'
        if (form[other]) go('plan')
        else go('search', other)
      },
      search: () => plan(form),
      replan: (patch) => {
        const next = { ...state.trip, ...patch }
        dispatch({ type: 'update', patch: next })
        plan(next)
      },
      viewDeparture: (iso) => {
        clock.set(null)
        // The window search already holds the routes for the departure it chose.
        const known = analysis && choicesOf(analysis).some((r) => Date.parse(r.departure) === Date.parse(iso))
        if (known) dispatch({ type: 'restore', analysis })
        else dispatch({ type: 'request', body: buildRequest(state.trip, iso), trip: state.trip, keepAnalysis: true })
        if (screen === 'playback') back()
      },
      cancel: () => {
        dispatch({ type: 'cancel' })
        if (!usable(state)) go('plan')
      },
      select: (id) => {
        clock.set(null)
        dispatch({ type: 'select', id })
      },
      setSnap: (snap) => dispatch({ type: 'snap', snap }),
      setTryDeparture: (departure) => dispatch({ type: 'try', departure }),
      setLayers: (patch) => dispatch({ type: 'layers', patch }),
      scenarios: client.scenarios ? (signal) => client.scenarios!(signal) : null,
      startDemo: (scenario, settings) => {
        const place = (name: string, at: { lat: number; lon: number }) => PLACES.find((p) => p.name === name) ?? { name, area: '', ...at }
        const next: TripForm = {
          ...form,
          origin: place(scenario.origin, scenario.origin_point),
          destination: place(scenario.destination, scenario.destination_point),
          when: 'now',
          demo: {
            scenario: scenario.id,
            title: scenario.title,
            visibilityM: settings?.visibilityM ?? null,
            snapshot: settings?.snapshot ?? false,
          },
        }
        dispatch({ type: 'update', patch: next })
        plan(next)
      },
    }),
    [state, form, analysis, screen, clock, weather, view, selected, shown, go, back, plan, client],
  )

  return <JourneyContext value={journey}>{children}</JourneyContext>
}
