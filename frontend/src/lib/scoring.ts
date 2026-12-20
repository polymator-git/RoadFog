import type { ApiRoute } from '../api/types'
import type { RouteView } from './journey'
import { duration } from './time'
import { LEVEL_LABEL, metresText } from './visibility'

// Words for how the server scored routes (CostCompare).

export const minutes = (s: number | null | undefined) => (s === null || s === undefined ? '–' : s < 30 ? '0 min' : duration(s))
export const weightText = (w: number) => `×${w >= 10 ? Math.round(w) : Number(w.toFixed(2))}`

export function worst(route: ApiRoute): string {
  const f = route.fog_summary
  if (!f) return '–'
  if (f.worst_band === 'unknown') return 'No forecast'
  return f.minimum_visibility_m !== null ? `${LEVEL_LABEL[f.worst_band]}, ${metresText(f.minimum_visibility_m)}` : LEVEL_LABEL[f.worst_band]
}

/** "The fastest route is 18 min quicker but has 31 min of fog risk ..." for one route against the recommended one. */
export function whyText(route: RouteView, best: RouteView, weight: number | null): string | null {
  const r = route.api
  const b = best.api
  const rFog = r.exposure.value
  const bFog = b.exposure.value
  if (rFog === null || bFog === null || !r.cost_breakdown?.total_s || !b.cost_breakdown?.total_s) return null
  const quicker = b.drive_s - r.drive_s
  const moreFog = rFog - bFog
  const lead = r.cost_breakdown.total_s - b.cost_breakdown.total_s
  const breakEven = r.vs_recommended?.break_even_fog_weight ?? null
  const time = Math.abs(quicker) < 60 ? 'takes about as long' : quicker > 0 ? `is ${duration(quicker)} quicker` : `is ${duration(-quicker)} slower`
  const fog = Math.abs(moreFog) < 30 ? 'about the same fog risk' : moreFog > 0 ? `${duration(moreFog)} more fog risk` : `${duration(-moreFog)} less fog risk`
  let flip = ''
  if (breakEven !== null && weight !== null) {
    flip = moreFog > 0
      ? ` It would win only if fog counted less than ${weightText(breakEven)} (you chose ${weightText(weight)}).`
      : ` It would win if fog counted more than ${weightText(breakEven)} (you chose ${weightText(weight)}).`
  } else if (moreFog >= -30 && quicker <= 60) {
    flip = ' It is no better on time or fog, so no fog weight makes it win.'
  }
  // "but" only where the route gains on one count and loses on the other.
  const mixed = (quicker > 0 && moreFog > 0) || (quicker < 0 && moreFog < 0)
  return `${route.title} (${route.name}) ${time} ${mixed ? 'but has' : 'and has'} ${fog}: ${duration(Math.max(0, lead))} more in total.${flip}`
}
