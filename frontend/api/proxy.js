// Vercel Function: forwards the browser's /api/* requests to the FogRoute
// backend behind the AWS load balancer, adding the origin secret the load
// balancer requires. The secret lives only in this function's environment; it
// never reaches the browser.
//
// vercel.json rewrites /api/<path> to /api/proxy?__path=<path>, keeping the
// original query string alongside.
//
// Environment (Vercel project settings, never committed):
//   FOGROUTE_ORIGIN_URL     e.g. http://fogroute-alb-....elb.amazonaws.com
//   FOGROUTE_ORIGIN_SECRET  value of the X-Origin-Verify header

const PATH_PARAM = '__path'
const SAFE_PATH = /^[A-Za-z0-9._~\-/]+$/
const MAX_BODY_BYTES = 1_000_000
// The backend answers within time_budget_s (at most 120 s) + 10 s.
const UPSTREAM_TIMEOUT_MS = 140_000

// Request headers passed on to the backend; everything else (cookies, auth, host) is dropped.
const FORWARD_REQUEST = ['accept', 'accept-language', 'content-type', 'user-agent']
// Response headers passed back to the browser. fetch() has already decoded the
// body, so content-encoding and content-length must not be copied.
const FORWARD_RESPONSE = ['content-type', 'cache-control', 'retry-after', 'etag', 'last-modified', 'vary']

function problem(status, code, message) {
  return Response.json({ detail: { code, message } }, { status, headers: { 'cache-control': 'no-store' } })
}

async function handle(request) {
  const origin = (process.env.FOGROUTE_ORIGIN_URL || '').trim().replace(/\/+$/, '')
  const secret = (process.env.FOGROUTE_ORIGIN_SECRET || '').trim()
  if (!origin || !secret) {
    console.error('proxy: FOGROUTE_ORIGIN_URL or FOGROUTE_ORIGIN_SECRET is not set')
    return problem(503, 'proxy_not_configured', 'The routing server is not configured.')
  }

  const url = new URL(request.url)
  const path = url.searchParams.get(PATH_PARAM) || ''
  if (!path || !SAFE_PATH.test(path) || path.split('/').some((part) => part === '..' || part === '.')) {
    return problem(404, 'not_found', 'Not found.')
  }
  url.searchParams.delete(PATH_PARAM)
  const query = url.searchParams.toString()
  const target = `${origin}/api/${path}${query ? `?${query}` : ''}`

  const headers = new Headers()
  for (const name of FORWARD_REQUEST) {
    const value = request.headers.get(name)
    if (value) headers.set(name, value)
  }
  headers.set('x-origin-verify', secret)
  const client = (request.headers.get('x-forwarded-for') || '').split(',')[0].trim()
  if (client) headers.set('x-forwarded-for', client)
  headers.set('x-forwarded-proto', 'https')

  let body
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    body = await request.arrayBuffer()
    if (body.byteLength > MAX_BODY_BYTES) return problem(413, 'too_large', 'The request is too large.')
  }

  let upstream
  try {
    upstream = await fetch(target, {
      method: request.method,
      headers,
      body,
      redirect: 'manual',
      signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
    })
  } catch (error) {
    const timedOut = error?.name === 'TimeoutError'
    console.error(`proxy: ${request.method} /api/${path} failed: ${error?.name}: ${error?.message}`)
    return timedOut
      ? problem(504, 'backend_timeout', 'The routing server took too long.')
      : problem(502, 'backend_unreachable', 'The routing server is not reachable.')
  }

  // A 403 here means the load balancer rejected the secret: a configuration
  // fault on our side, not something the browser did.
  if (upstream.status === 403 && !(upstream.headers.get('content-type') || '').includes('json')) {
    console.error('proxy: load balancer refused the origin secret (403)')
    return problem(502, 'backend_refused', 'The routing server is not reachable.')
  }

  const out = new Headers()
  for (const name of FORWARD_RESPONSE) {
    const value = upstream.headers.get(name)
    if (value) out.set(name, value)
  }
  if (!out.has('cache-control')) out.set('cache-control', 'no-store')
  return new Response(request.method === 'HEAD' ? null : upstream.body, { status: upstream.status, headers: out })
}

export const GET = handle
export const HEAD = handle
export const POST = handle
export const PUT = handle
export const PATCH = handle
export const DELETE = handle
export const OPTIONS = handle
