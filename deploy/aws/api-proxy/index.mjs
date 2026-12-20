// Lambda function behind a function URL: forwards the browser's /api/*
// requests to the FogRoute backend behind the AWS load balancer, adding the
// origin secret the load balancer requires. It replaces frontend/api/proxy.js
// (the Vercel function) for the Amplify-hosted frontend and keeps its rules.
// The secret lives only in this function's environment; it never reaches the
// browser. CORS (which sites may call this) is set on the function URL, not here.
//
// Environment:
//   FOGROUTE_ORIGIN_URL     e.g. http://fogroute-alb-....elb.amazonaws.com
//   FOGROUTE_ORIGIN_SECRET  value of the X-Origin-Verify header

const SAFE_PATH = /^\/api\/[A-Za-z0-9._~\-/]+$/
const MAX_BODY_BYTES = 1_000_000
// The backend answers within time_budget_s (at most 120 s) + 10 s; the function times out at 150 s.
const UPSTREAM_TIMEOUT_MS = 140_000

const FORWARD_REQUEST = ['accept', 'accept-language', 'content-type', 'user-agent']
const FORWARD_RESPONSE = ['content-type', 'cache-control', 'retry-after', 'etag', 'last-modified', 'vary']
const BINARY = /^(image|font|audio|video)\/|octet-stream|protobuf|zip/

function problem(statusCode, code, message) {
  return {
    statusCode,
    headers: { 'content-type': 'application/json', 'cache-control': 'no-store' },
    body: JSON.stringify({ detail: { code, message } }),
  }
}

export async function handler(event) {
  const origin = (process.env.FOGROUTE_ORIGIN_URL || '').trim().replace(/\/+$/, '')
  const secret = (process.env.FOGROUTE_ORIGIN_SECRET || '').trim()
  if (!origin || !secret) {
    console.error('proxy: FOGROUTE_ORIGIN_URL or FOGROUTE_ORIGIN_SECRET is not set')
    return problem(503, 'proxy_not_configured', 'The routing server is not configured.')
  }

  const http = event.requestContext?.http ?? {}
  const method = http.method || 'GET'
  const path = event.rawPath || ''
  if (!SAFE_PATH.test(path) || path.split('/').some((part) => part === '..' || part === '.')) {
    return problem(404, 'not_found', 'Not found.')
  }
  const query = event.rawQueryString || ''
  const target = `${origin}${path}${query ? `?${query}` : ''}`

  const incoming = event.headers || {}
  const headers = new Headers()
  for (const name of FORWARD_REQUEST) if (incoming[name]) headers.set(name, incoming[name])
  headers.set('x-origin-verify', secret)
  if (http.sourceIp) headers.set('x-forwarded-for', http.sourceIp)
  headers.set('x-forwarded-proto', 'https')

  let body
  if (method !== 'GET' && method !== 'HEAD' && event.body) {
    body = event.isBase64Encoded ? Buffer.from(event.body, 'base64') : Buffer.from(event.body, 'utf8')
    if (body.byteLength > MAX_BODY_BYTES) return problem(413, 'too_large', 'The request is too large.')
  }

  let upstream
  try {
    upstream = await fetch(target, { method, headers, body, redirect: 'manual', signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS) })
  } catch (error) {
    console.error(`proxy: ${method} ${path} failed: ${error?.name}: ${error?.message}`)
    return error?.name === 'TimeoutError'
      ? problem(504, 'backend_timeout', 'The routing server took too long.')
      : problem(502, 'backend_unreachable', 'The routing server is not reachable.')
  }

  if (upstream.status === 403 && !(upstream.headers.get('content-type') || '').includes('json')) {
    console.error('proxy: load balancer refused the origin secret (403)')
    return problem(502, 'backend_refused', 'The routing server is not reachable.')
  }

  const out = {}
  for (const name of FORWARD_RESPONSE) {
    const value = upstream.headers.get(name)
    if (value) out[name] = value
  }
  if (!out['cache-control']) out['cache-control'] = 'no-store'
  if (method === 'HEAD') return { statusCode: upstream.status, headers: out, body: '' }
  const bytes = Buffer.from(await upstream.arrayBuffer())
  const binary = BINARY.test(out['content-type'] || '')
  return {
    statusCode: upstream.status,
    headers: out,
    body: binary ? bytes.toString('base64') : bytes.toString('utf8'),
    isBase64Encoded: binary,
  }
}
