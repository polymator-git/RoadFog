import type { RouteView } from '../lib/journey'

// Chooses where each route's label goes on the screen: on a stretch the other
// routes do not share, inside the part of the map that is not covered, and clear
// of the pins and of labels already placed.

export interface Box {
  left: number
  top: number
  right: number
  bottom: number
}
export type Side = 'left' | 'right'
export interface LabelSpot {
  id: string
  /** [lat, lon] the label points at. */
  at: [number, number]
  side: Side
}

/** Includes the tail. The label stands on its point, up and to one side. */
export const LABEL = { width: 98, height: 44 }
const SAME_ROAD_PX = 5

const overlap = (a: Box, b: Box) =>
  Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left)) * Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top))

interface Input {
  routes: RouteView[]
  selectedId: string | null
  project: (lat: number, lon: number) => { x: number; y: number }
  /** The uncovered part of the map. */
  view: Box
  /** Pins and controls. */
  taken: Box[]
}

export function placeLabels({ routes, selectedId, project, view, taken }: Input): LabelSpot[] {
  const lines = routes.map((route) => {
    const step = Math.max(1, Math.floor(route.line.length / 260))
    return route.line.filter((_, i) => i % step === 0).map((at) => ({ at, ...project(at[0], at[1]) }))
  })
  const boxes = [...taken]
  const spots: LabelSpot[] = []
  // The selected route's label is placed first, so it gets the best spot.
  const order = routes.map((_, i) => i).sort((a, b) => Number(routes[b].id === selectedId) - Number(routes[a].id === selectedId))
  for (const i of order) {
    const others = lines.filter((_, j) => j !== i).flat()
    let best: { spot: LabelSpot; box: Box } | null = null
    let bestCost = Infinity
    for (const point of lines[i]) {
      if (point.x < view.left || point.x > view.right || point.y < view.top || point.y > view.bottom) continue
      const apart = others.length === 0 ? Infinity : Math.min(...others.map((o) => Math.hypot(o.x - point.x, o.y - point.y)))
      for (const side of ['right', 'left'] as const) {
        const left = side === 'right' ? point.x : point.x - LABEL.width
        const box = { left, right: left + LABEL.width, top: point.y - LABEL.height, bottom: point.y }
        if (box.left < view.left || box.right > view.right || box.top < view.top || box.bottom > view.bottom) continue
        const covered = boxes.reduce((sum, other) => sum + overlap(box, other), 0)
        // Leave the attachment point itself out: every label touches its own line there.
        const hidden = lines.flat().filter((p) => p.x > box.left + 10 && p.x < box.right - 10 && p.y > box.top && p.y < box.bottom).length
        const middle = Math.abs(point.y - (view.top + view.bottom) / 2) / (view.bottom - view.top)
        const cost = covered * 2 + (apart < SAME_ROAD_PX ? 400 : Math.max(0, 14 - apart) * 4) + hidden * 12 + middle * 30
        if (cost < bestCost) {
          bestCost = cost
          best = { spot: { id: routes[i].id, at: point.at, side }, box }
        }
      }
    }
    // A label that would mostly cover another one is better left off: the list has every route.
    if (best && boxes.every((other) => overlap(best.box, other) < 300)) {
      spots.push(best.spot)
      boxes.push(best.box)
    }
  }
  return spots
}
