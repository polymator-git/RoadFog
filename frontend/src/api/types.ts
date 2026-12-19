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
    max_routes?: number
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
  /** Only from models with a point forecast. */
  predicted_visibility_m?: number | null
}

/** Why the recommended route comes first, in the server's words, and how far to trust it. */
export interface Recommendation {
  route: string | null
  reasons: string[]
  cautions: string[]
  versus_fastest?: {
    extra_drive_s: number
    extra_m: number
    exposure_avoided: number | null
    exposure_avoided_ratio: number | null
  } | null
  departure?: { later_is_better: boolean; best: string; wait_s: number; exposure_avoided: number | null; arrival_change_s: number }
  search?: { exact: boolean; proven_gap: number | null; time_buckets_s: number | null; departures_complete: boolean | null }
  unknown_m?: number
}

export interface ForecastInfo {
  provider: string
  weather_model: string
  retrieved_at: string | null
  age_s: number | null
  /** An older forecast, because a newer one could not be loaded. */
  stale: boolean
  missing_share: number
  /** Start of the weather model run the forecast comes from; the oldest one counts. */
  model_run?: string | null
  /** Why some of it is old or missing, and when asking again may help. */
  problem?: { reason: 'quota_exhausted' | 'service_unavailable' | 'cache_unavailable'; retry_at: string | null } | null
  valid_from: string
  valid_to: string
}

/** How many really different routes there are and, if fewer than wanted, why. */
export interface Choices {
  wanted: number
  found: number
  reason: 'detour_limit' | 'similar_only' | 'no_other_road' | 'time' | null
  message: string | null
  /** With `detour_limit`: extra driving the next different road would take. */
  next_extra_s: number | null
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
  vs_recommended?: {
    extra_drive_s: number
    extra_m: number
    exposure_change: number | null
    exposure_change_ratio: number | null
    shared_road_ratio: number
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
  recommendation?: Recommendation | null
  /** Null for models that are not forecasts. */
  forecast?: ForecastInfo | null
  routes: ApiRoute[]
  departure_optimisation: {
    status?: string
    best: DepartureOption | null
    leave_now: DepartureOption | null
    options: DepartureOption[]
  } | null
  choices?: Choices | null
  /** Having roads says nothing about having a forecast, nor the other way round. */
  coverage?: {
    roads: { status: string; region: string | null; osm_timestamp: string | null }
    forecast: { status: 'full' | 'partial' | 'none' | 'not_loaded' | 'synthetic'; unknown_m: number | null; grid_deg: number | null; valid_to: string | null }
  }
  rejected: { role: string; reason: string }[]
  scales: { time_s: number; distance_m: number; exposure: number } | null
  provenance: { exposure: { model: string; source: string; units: string; synthetic: boolean } }
  warnings: string[]
  disclaimer: string
}

/** GET /api/v1/forecast/field: hourly clouds and fog over an area. Null is "no forecast", never "clear". */
export interface ForecastFieldResponse {
  status: 'ok' | 'partial' | 'unavailable'
  synthetic: boolean
  provider: string
  weather_model: string
  retrieved_at: string | null
  age_s: number | null
  stale: boolean
  valid_from: string
  valid_to: string
  fog_coverage: number
  /** Values run along rows, from the south-west corner. */
  grid: { south: number; west: number; step_deg: number; rows: number; columns: number }
  classes: { level: 'none' | 'light' | 'moderate' | 'dense'; from_index: number }[]
  frames: {
    valid_time: string
    cloud_cover_percent: (number | null)[]
    visibility_m: (number | null)[]
    fog_index: (number | null)[]
  }[]
}

export interface RoutingStatus {
  regions: string[]
  storage_error: string | null
  default_exposure_model: string
  synthetic_exposure_models: string[]
  synthetic_exposure_allowed: boolean
}
