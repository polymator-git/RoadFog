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
  exposure?: {
    model?: string
    patches?: FogPatch[]
    coverage_hours?: number
    /** `demo_scenario` only: a simulated scenario, never a forecast. */
    scenario?: string
    scenario_visibility_m?: number | null
    scenario_snapshot?: boolean
  }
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
  /** The same stretch at free flow; less than duration_s where forecast fog slows driving. */
  free_flow_s?: number | null
  /** Only from models with a point forecast. */
  predicted_visibility_m?: number | null
  /** Band of the visibility scale (IMD fog categories) or `unknown`. */
  visibility_band?: VisibilityBandId | 'unknown'
  /** Fog-risk seconds per second driven here. */
  fog_risk_rate?: number | null
  /** The station model's P(visibility < 1 km); it predicts no visibility. */
  fog_probability?: number | null
  /** The forecast time the prediction is for: when the vehicle is expected here. */
  data_valid_time?: string | null
  data_source?: string | null
}

export type VisibilityBandId = 'clear' | 'shallow' | 'moderate' | 'dense' | 'very_dense'

export interface VisibilityBand {
  id: VisibilityBandId
  label: string
  colour: string
  /** Visibility from `min_m` (inclusive) to `max_m` (exclusive); null is unbounded. */
  min_m: number | null
  max_m: number | null
}

export interface VisibilityScale {
  standard: string
  low_visibility_m: number
  bands: VisibilityBand[]
  severity_anchors: { visibility_m: number; severity: number }[]
  severity_units: string
}

/** What the driver meets along one route. */
export interface FogSummary {
  minimum_visibility_m: number | null
  worst_band: VisibilityBandId | 'unknown'
  low_visibility_s: number
  dense_fog_s: number
  unknown_s: number
  peak_fog_risk_rate: number | null
  first_low_visibility: { after_s: number; after_m: number; visibility_m: number; band: VisibilityBandId; at: string | null } | null
  low_visibility_segments: number
  unknown_segments: number
}

/** Each objective term in equivalent seconds of driving. */
export interface CostBreakdown {
  time_s: number | null
  distance_s: number | null
  fog_s: number | null
  total_s: number | null
  fog_weight: number | null
}

export interface ScenarioInfo {
  id: string
  title: string
  question: string
  expectation: string
  simulated: true
  snapshot: boolean
  label: string
  origin: { name: string; lat: number; lon: number }
  destination: { name: string; lat: number; lon: number }
  adjustable: string
  patches: { lat: number; lon: number; radius_m: number; visibility_m: number; from: string; to: string; label: string }[]
}

export interface ScenarioSummary {
  id: string
  title: string
  question: string
  expectation: string
  origin: string
  destination: string
  origin_point: LatLon
  destination_point: LatLon
  adjustable: string
  default_visibility_m: number
  /** Offers the comparison with fog frozen at departure. */
  snapshot_comparison: boolean
}

export interface ScenarioCatalogue {
  model: string
  simulated: true
  available: boolean
  scenarios: ScenarioSummary[]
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
  /** Seconds the forecast fog adds to the drive by slowing it; 0 at free flow. */
  fog_delay_s?: number | null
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
  cost_breakdown?: CostBreakdown | null
  fog_summary?: FogSummary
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
    /** Extra cost against the recommended route, in equivalent seconds at the weights asked for. */
    extra_cost_s?: number | null
    /** The fog weight at which this route and the recommended one would cost the same. */
    break_even_fog_weight?: number | null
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
  objective?: {
    formula: string
    fog_weight: number | null
    time_weight: number
    exposure_weight: number
    fog_risk_on_time_scale: boolean
    visibility_scale: VisibilityScale | null
  }
  /** Which route would win at other fog weights; exact for these routes. */
  weight_sensitivity?: { fog_weight: number; winner: string; costs_s: Record<string, number> }[] | null
  /** Only for the simulated `demo_scenario` model. */
  scenario?: ScenarioInfo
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
  visibility_scale?: VisibilityScale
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

// --- navigation (/api/v1/navigation) ---

export interface NavigationStart {
  route: OptimizeRequest
  /** Positions that do not come from a real receiver. Every answer repeats it. */
  simulated: boolean
  /** [lat, lon] of the route already chosen: followed without planning. */
  follow: [number, number][]
  /** Replan every few minutes for a newer forecast, even on the road. */
  refresh_forecast: boolean
}

export interface NavigationStarted {
  session_id: string
  simulated: boolean
  following: 'given' | 'planned'
  warning: string | null
}

export interface NavigationFix {
  lat: number
  lon: number
  timestamp: string
  accuracy_m?: number | null
  heading_deg?: number | null
  speed_mps?: number | null
  force_reroute?: boolean
}

export type NavigationReason =
  | 'on_route'
  | 'off_route_unconfirmed'
  | 'off_route_retry_pending'
  | 'poor_accuracy'
  | 'out_of_order_position'
  | 'refresh_interval_not_reached'
  | 'replan_in_progress'
  | 'off_route'
  | 'forced'
  | 'forecast_refresh'
  | `replan_failed: ${string}`

export interface NavigationUpdate {
  session_id: string
  simulated: boolean
  rerouted: boolean
  reason: NavigationReason
  /** The new plan when rerouted. */
  remaining_route: OptimizeResponse | null
  off_route_fixes: number
  distance_from_route_m?: number
  off_route_threshold_m?: number
}
