import type { ApiError } from '../api/errors'
import { hasSize, PRIORITIES, VEHICLES, type TripForm } from '../state/journeyContext'
import type { DepartureAdvice, JourneyView, RouteView, Stretch } from './journey'
import { clockOf, clockSince, distance, duration, regionIso, signed } from './time'

// The interface's sentences in one place, so every part says the same thing.
// Exposure is an uncalibrated score: it is only ever compared, never turned
// into minutes of fog or a chance of anything.

export const tripTitle = (form: TripForm) =>
  form.origin && form.destination ? `${form.origin.name} to ${form.destination.name}` : 'Plan a trip'

/**
 * Why the server refused a trip for where it is: a place outside India, or a
 * place in India that this server's road map does not reach yet. The two need
 * different answers, so they are never worded the same.
 */
export function coverageText(error: ApiError, form: TripForm): { title: string; help: string } {
  const roles = ['origin', 'destination'] as const
  const name = (role: (typeof roles)[number]) => form[role]?.name ?? (role === 'origin' ? 'The start' : 'The destination')
  const failing = (test: (p: { in_india: boolean; covered: boolean }) => boolean) =>
    roles.filter((role) => error.points[role] && test(error.points[role]))
  if (error.kind === 'outside_india') {
    const abroad = failing((p) => !p.in_india)
    return {
      title: abroad.length === 1 ? `${name(abroad[0])} is outside India` : 'These places are outside India',
      help: 'FogRoute plans drives within India. Choose a start and destination in India.',
    }
  }
  const uncovered = failing((p) => !p.covered)
  if (uncovered.length === 1) {
    const place = name(uncovered[0])
    return {
      title: `No road map for ${place} yet`,
      help: `${place} is in India, but this server’s road map doesn’t reach it yet. Choose a place inside the area it covers.`,
    }
  }
  if (uncovered.length === 2) {
    return {
      title: 'No road map for these places yet',
      help: 'Both places are in India, but this server’s road map doesn’t reach them yet.',
    }
  }
  if (roles.every((role) => error.points[role]?.covered)) {
    return {
      title: 'These places are on different road maps',
      help: 'This server can’t yet plan a drive from one of its road maps to another.',
    }
  }
  return { title: 'That trip is outside the road map', help: 'This server has no road map for one of those places.' }
}

export function preferenceText(form: TripForm): string {
  const sized = hasSize(form.vehicle) && Object.values(form.size).some((x) => x)
  return `${PRIORITIES[form.priority].short}, up to ${form.detourMinutes} min extra${sized ? ', size limits set' : ''}`
}

export const vehicleOf = (form: TripForm) => VEHICLES.find((v) => v.mode === form.vehicle) ?? VEHICLES[0]

export const score = (value: number | null) => (value === null ? 'unknown' : value > 0 && value < 1 ? 'under 1' : String(Math.round(value)))

/** Too small to be worth choosing a route over, so no percentages are made of it. */
export function isLittle(value: number, view: JourneyView): boolean {
  return view.absoluteLevels ? value < 60 : value <= (view.scales?.exposure ?? 0) * 0.05
}

export function exposureShort(route: RouteView, view: JourneyView): string {
  const { value } = route.api.exposure
  if (view.outdated && value !== null) return 'Old forecast'
  if (value === null) return route.forecast === 'none' ? 'No forecast' : 'Forecast incomplete'
  if (value < 1) return 'No fog predicted'
  if (view.timeUnits) return isLittle(value, view) ? 'Little fog risk' : `${duration(value)} fog risk`
  return isLittle(value, view) ? 'Little fog' : `Exposure ${score(value)}`
}

/** "86% lower", "3 times higher", or null when either side is unknown or both are negligible. */
export function exposureChange(value: number | null, base: number | null, view: JourneyView): { lower: boolean; text: string } | null {
  if (value === null || base === null || view.outdated) return null
  if ((isLittle(value, view) && isLittle(base, view)) || Math.abs(value - base) < 1) return null
  if (value < base) {
    const cut = Math.round((1 - value / base) * 100)
    return { lower: true, text: cut >= 99 ? 'almost all of it avoided' : `${cut}% lower` }
  }
  if (isLittle(base, view)) {
    // Fog-risk time reads as minutes; other models only have a score.
    const text = view.timeUnits
      ? `${duration(value)} of fog risk against ${base < 30 ? 'none' : duration(base)}`
      : `${score(value)} against ${score(base)}`
    return { lower: false, text }
  }
  const times = value / base
  return { lower: false, text: times >= 2 ? `about ${Math.round(times)} times higher` : `${Math.round((times - 1) * 100)}% higher` }
}

/** "94% lower than leaving at 06:00" */
export function changeAgainst(change: NonNullable<ReturnType<typeof exposureChange>>, what: string): string {
  const text = change.text.charAt(0).toUpperCase() + change.text.slice(1)
  return /(lower|higher)$/.test(text) ? `${text} than ${what}` : `${text}, compared with ${what}`
}

export interface TradeOff {
  /** Seconds of driving and of arrival against the route compared with. */
  driveS: number
  arriveS: number
  exposure: ReturnType<typeof exposureChange>
  against: RouteView
}

/** What the route costs and gains against the fastest one; null for the fastest itself. */
export function tradeOff(route: RouteView, view: JourneyView): TradeOff | null {
  const fastest = view.routes.find((r) => r.api.roles.includes('fastest'))
  if (!fastest || fastest.id === route.id) return null
  return {
    driveS: route.api.drive_s - fastest.api.drive_s,
    arriveS: (Date.parse(route.api.arrival) - Date.parse(fastest.api.arrival)) / 1000,
    exposure: exposureChange(route.api.exposure.value, fastest.api.exposure.value, view),
    against: fastest,
  }
}

export interface Versus {
  /** "+20 min", "Same time" */
  time: string
  /** "16 km more" */
  road: string
  /** "5% higher exposure"; null when it cannot be compared. */
  fog: string | null
}

/** The route against the recommended one, or against the fastest when none is recommended; null for that one itself. */
export function versus(route: RouteView, view: JourneyView): Versus | null {
  const base = view.routes.find((r) => r.id === view.recommendedId) ?? view.routes.find((r) => r.api.roles.includes('fastest'))
  if (!base || base.id === route.id) return null
  const seconds = route.api.drive_s - base.api.drive_s
  const metres = route.api.length_m - base.api.length_m
  const a = route.api.exposure.value
  const b = base.api.exposure.value
  const change = exposureChange(a, b, view)
  return {
    time: Math.abs(seconds) < 30 ? 'Same time' : signed(seconds, duration(seconds)),
    road: Math.abs(metres) < 500 ? 'same distance' : `${distance(Math.abs(metres))} ${metres > 0 ? 'more' : 'less'}`,
    fog: a === null || b === null || view.outdated ? null : !change ? 'much the same fog' : /(lower|higher)$/.test(change.text) ? `${change.text} exposure` : change.text,
  }
}

const lowerFirst = (text: string) => text.charAt(0).toLowerCase() + text.slice(1)

/** The choice in one sentence. */
export function verdict(route: RouteView, view: JourneyView): string {
  const { value } = route.api.exposure
  const cost = tradeOff(route, view)
  if (value === null || view.outdated) {
    const time = cost ? `${duration(cost.driveS)} longer than the fastest route.` : 'The fastest route.'
    if (view.outdated) return `${time} Fog isn’t compared: the forecast is out of date.`
    return `${time} Fog can’t be compared: ${view.routes.every((r) => r.forecast === 'none') ? 'there is no forecast for this trip' : 'the forecast doesn’t cover the whole trip'}.`
  }
  if (cost) {
    const longer = `${duration(cost.driveS)} longer than the fastest route`
    if (!cost.exposure) return `${longer}. Predicted fog is much the same on both.`
    if (!cost.exposure.lower) return `${longer}, with higher predicted fog exposure.`
    return cost.exposure.text.startsWith('almost')
      ? `${longer}, avoiding almost all of its predicted fog exposure.`
      : `${longer}, for ${cost.exposure.text} predicted fog exposure.`
  }
  const best = view.routes.find((r) => r.id === view.recommendedId)
  if (!best || best.id === route.id) {
    if (value < 1) return 'The fastest route, and no fog is predicted on it at these times.'
    if (route.api.roles.includes('lowest_exposure')) return 'The fastest route also has the lowest predicted fog exposure.'
    const clearest = [...view.routes].sort((a, b) => (a.api.exposure.value ?? Infinity) - (b.api.exposure.value ?? Infinity))[0]
    const extra = duration(clearest.api.drive_s - route.api.drive_s)
    return exposureChange(clearest.api.exposure.value, value, view)
      ? `The fastest route. Taking the one with the least predicted fog would add ${extra}.`
      : 'The fastest route. Predicted fog is much the same on the others.'
  }
  const saved = duration(best.api.drive_s - route.api.drive_s)
  const change = exposureChange(value, best.api.exposure.value, view)
  if (!change) return `${saved} quicker than the recommended route, with much the same predicted fog.`
  return change.text.includes('against')
    ? view.timeUnits
      ? `${saved} quicker than the recommended route, but with ${change.text}.`
      : `${saved} quicker than the recommended route. Exposure score ${change.text}.`
    : `${saved} quicker than the recommended route, but predicted fog exposure is ${change.text}.`
}

/** Why the engine put this route first, in terms of what was asked for. */
export function reasonText(view: JourneyView, trip: TripForm): string {
  if (!view.recommendedId && view.outdated) return 'No route is recommended, because the forecast is out of date.'
  if (!view.recommendedId) return 'No route is recommended, because their fog exposure can’t be compared.'
  const asked = lowerFirst(PRIORITIES[trip.priority].label)
  return `It scores best for what you asked: ${asked}, with up to ${trip.detourMinutes} min of extra driving.`
}

/** "Visibility down to 350 m". Rounded: forecasts are not that exact. */
export function visibilityText(metres: number | null): string | null {
  if (metres === null) return null
  const shown = metres >= 10_000 ? 'over 10 km' : metres >= 1000 ? `about ${(metres / 1000).toFixed(1)} km` : metres < 200 ? `about ${Math.max(10, Math.round(metres / 10) * 10)} m` : `about ${Math.round(metres / 50) * 50} m`
  return `Visibility down to ${shown}`
}

/** Where the forecast comes from and how old it is; null when there is none to speak of. */
export function forecastText(view: JourneyView): string | null {
  const { forecast } = view
  if (!forecast?.retrieved_at) return null
  return `${forecast.provider === 'open-meteo' ? 'Open-Meteo' : forecast.provider} forecast, loaded at ${clockOf(forecast.retrieved_at)}`
}

/** Why the forecast is old or missing, as a sentence; null when nothing went wrong. */
export function forecastProblemText(view: JourneyView, now = Date.now()): string | null {
  const problem = view.forecast?.problem
  if (!problem) return null
  if (problem.reason === 'cache_unavailable') return 'The server can’t read its stored forecasts.'
  if (problem.reason === 'service_unavailable') return 'The weather service isn’t answering.'
  // Rounded up: at the minute shown, the wait is over.
  const retry = problem.retry_at && regionIso(Math.ceil(Date.parse(problem.retry_at) / 60_000) * 60_000)
  return `The weather service’s allowance is used up for now${retry ? `. New forecasts can load from ${clockSince(regionIso(now), retry)}` : ''}.`
}

export function whereText(stretch: Stretch): string {
  const near = stretch.near ? `near ${stretch.near.name}` : ''
  if (stretch.road) return near ? `${stretch.road}, ${near}` : stretch.road
  return near ? `Local roads ${near}` : 'Local roads'
}

export const fogLengthText = (route: RouteView) =>
  route.forecast === 'none' ? 'Unknown' : route.fogM < 100 ? 'None predicted' : `${distance(route.fogM)} of ${distance(route.api.length_m)}`

/** "Leave at 08:00" and what it changes against the earliest departure, in words. */
export function adviceText({ best, earliest }: DepartureAdvice, view: JourneyView): { title: string; detail: string } {
  const title = `Leave at ${clockOf(best.departure)}`
  if (best.departure === earliest.departure) {
    return { title, detail: 'Waiting longer does not lower predicted fog exposure enough to be worth it.' }
  }
  const change = exposureChange(best.exposure, earliest.exposure, view)
  const fog = change?.lower ? (change.text.startsWith('almost') ? 'Avoids almost all predicted fog exposure' : `Predicted fog exposure ${change.text}`) : 'Much the same predicted fog'
  const later = best.arrival && earliest.arrival ? (Date.parse(best.arrival) - Date.parse(earliest.arrival)) / 1000 : 0
  const arrive = later ? `, arriving ${duration(later)} ${later > 0 ? 'later' : 'earlier'}` : ''
  return { title, detail: `${fog}${arrive}, compared with leaving at ${clockOf(earliest.departure)}.` }
}

/**
 * The scale exposure bars share: the worst of every route and departure looked
 * at. Scaled to the shown routes alone, a small score would fill its bar.
 */
export const peakExposure = (view: JourneyView) =>
  Math.max(
    1,
    view.scales?.exposure ?? 0,
    ...[...view.routes, ...(view.leaveNow ? [view.leaveNow] : [])].map((r) => r.api.exposure.value ?? 0),
    ...(view.advice?.options ?? []).map((o) => o.exposure ?? 0),
  )
