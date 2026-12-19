// Types for POST /api/v1/optimize-route. Source: docs/routing-api.md.
// Durations are seconds, distances metres, times ISO 8601 with an offset.

export interface LatLon {
  lat: number
  lon: number
}

export type VehicleMode = 'motorcar' | 'motorcycle' | 'hgv' | 'bus'

export interface VehicleSpec {
  mode: VehicleMode
  height_m?: number
  width_m?: number
  length_m?: number
  weight_t?: number
}

export interface FogPatch extends LatLon {
  radius_m: number
  intensity: number
  start: string
  end: string
}

export interface OptimizeRequest {
  origin: LatLon
  destination: LatLon
  departure_time: string
  latest_departure?: string
  preferences: {
    time_weight: number
    distance_weight: number
    exposure_weight: number
    max_extra_ratio: number | null
    max_extra_minutes: number | null
    wait_weight: number
  }
  vehicle: VehicleSpec
  exposure?: { model?: string; patches?: FogPatch[]; coverage_hours?: number }
  options: {
    alternatives: number
    time_budget_s: number
    time_resolution_s: number
    departure_step_minutes?: number
    departure_refine_minutes?: number
    include_geometry: boolean
    include_segments: boolean
  }
}

export type ExposureStatus = 'ok' | 'unavailable' | 'outside_horizon'

export type RouteRole =
  | 'fastest'
  | 'lowest_exposure'
  | 'balanced'
  | 'shortest'
  | 'alternative'
  | 'pareto'
  | 'leave_now'

export interface ApiSegment {
  road_class: string
  name: string | null
  entry: string
  exit: string
  length_m: number
  duration_s: number
  exposure: number | null
  exposure_status: ExposureStatus
  geometry_start: number
}

export interface ApiRoute {
  id: string
  roles: RouteRole[]
  explanation: string
  departure: string
  arrival: string
  wait_s: number
  drive_s: number
  total_s: number
  length_m: number
  exposure: { value: number | null; status: ExposureStatus; units: string; synthetic: boolean }
  objective: {
    value: number | null
    time: number | null
    distance: number | null
    exposure: number | null
    rankable: boolean
  }
  approximate: boolean
  valid: boolean
  geometry?: [number, number][]
  segments?: ApiSegment[]
  vs_fastest?: {
    extra_drive_s: number
    extra_m: number
    arrival_change_s: number
    exposure_change: number | null
    exposure_change_ratio: number | null
  }
}

export interface DepartureOption {
  departure: string
  wait_s: number
  status: string
  arrival: string | null
  drive_s: number | null
  exposure: number | null
  length_m: number | null
  objective: number | null
  approximate: boolean
}

export interface OptimizeResponse {
  status: string
  synthetic_exposure: boolean
  timezone: string
  requested_departure: string
  departure: string | null
  recommended: string | null
  routes: ApiRoute[]
  departure_optimisation: {
    best: DepartureOption | null
    leave_now: DepartureOption | null
    options: DepartureOption[]
  } | null
  rejected: { role: string; reason: string }[]
  scales: { time_s: number; distance_m: number; exposure: number } | null
  provenance: { exposure: { model: string; source: string; units: string; synthetic: boolean } }
  warnings: string[]
  disclaimer: string
}

export interface RoutingStatus {
  regions: string[]
  storage_error: string | null
  default_exposure_model: string
  synthetic_exposure_models: string[]
  synthetic_exposure_allowed: boolean
}
