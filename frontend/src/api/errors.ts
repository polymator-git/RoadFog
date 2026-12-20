export type ApiErrorKind =
  | 'unreachable'
  | 'timeout'
  | 'outside_india'
  | 'outside_coverage'
  | 'too_large'
  | 'roads_unavailable'
  | 'no_forecast_model'
  | 'invalid'
  | 'not_found'
  | 'server'

/** For coverage refusals: per trip end, whether it is in India and on the server's road map. */
export type PointCoverage = Partial<Record<'origin' | 'destination', { in_india: boolean; covered: boolean }>>

export class ApiError extends Error {
  readonly kind: ApiErrorKind
  readonly points: PointCoverage

  constructor(kind: ApiErrorKind, message: string, points: PointCoverage = {}) {
    super(message)
    this.name = 'ApiError'
    this.kind = kind
    this.points = points
  }
}

const KIND_BY_CODE: Record<string, ApiErrorKind> = {
  backend_unreachable: 'unreachable',
  outside_india: 'outside_india',
  outside_coverage: 'outside_coverage',
  graph_too_large: 'too_large',
  storage_unavailable: 'roads_unavailable',
  synthetic_exposure_disabled: 'no_forecast_model',
  unknown_exposure_model: 'no_forecast_model',
  invalid_request: 'invalid',
  timeout: 'timeout',
  navigation_not_found: 'not_found',
}

/** Turns any error body the API documents (both `detail` shapes) into an ApiError. */
export function errorFromBody(status: number, body: unknown): ApiError {
  const detail = (body as { detail?: unknown } | null)?.detail
  if (Array.isArray(detail)) {
    const first = detail[0] as { msg?: string } | undefined
    return new ApiError('invalid', first?.msg ?? 'The request was not valid.')
  }
  if (detail && typeof detail === 'object') {
    const { code = '', message = '', points } = detail as { code?: string; message?: string; points?: PointCoverage }
    return new ApiError(KIND_BY_CODE[code] ?? 'server', message, points ?? {})
  }
  if (status === 504) return new ApiError('timeout', 'The routing server took too long.')
  if (status === 502) return new ApiError('unreachable', 'The routing server is not reachable.')
  return new ApiError('server', `The routing server returned status ${status}.`)
}
