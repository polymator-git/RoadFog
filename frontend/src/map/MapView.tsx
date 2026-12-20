import { lazy, Suspense } from 'react'

/** How far the interface reaches over each edge of the map, in pixels. */
export interface Insets {
  top: number
  right: number
  bottom: number
  left: number
}

// The map library is most of the download, so the interface does not wait for it.
const RouteMap = lazy(() => import('./RouteMap'))

export function MapView({ insets }: { insets: Insets }) {
  return (
    <Suspense fallback={<div className="map" />}>
      <RouteMap insets={insets} />
    </Suspense>
  )
}
