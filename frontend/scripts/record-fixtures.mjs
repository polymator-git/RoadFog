// Records the sample trip the tests use from a running routing server:
//   node scripts/record-fixtures.mjs [api-url] [name ...]
// Names are "window" or a departure such as 0630; the default is all of them.
import { writeFile } from 'node:fs/promises'
import { createServer } from 'vite'

const [api = 'http://127.0.0.1:8010', ...only] = process.argv.slice(2)
const vite = await createServer({ server: { middlewareMode: true, ws: false }, appType: 'custom', logLevel: 'error' })
const { SAMPLE_TRIP } = await vite.ssrLoadModule('/tests/sample.ts')
const { buildRequest, toRequestWindow } = await vite.ssrLoadModule('/src/state/journeyContext.ts')
const { demoFogPatches } = await vite.ssrLoadModule('/src/lib/demoFog.ts')
const { levelOf } = await vite.ssrLoadModule('/src/lib/journey.ts')

const all = ['window', '0600', '0630', '0700', '0730', '0800', '0830', '0900', '0930', '1000']
const names = only.length ? only : all
const [earliest, latest] = toRequestWindow(SAMPLE_TRIP)
const patches = demoFogPatches(SAMPLE_TRIP.origin, SAMPLE_TRIP.destination, earliest, latest)

/** Joins neighbours with the same road and fog level; nothing the interface draws changes. */
function merge(segments) {
  const out = []
  for (const { road_class, name, entry, exit, length_m, duration_s, exposure, exposure_status, geometry_start } of segments) {
    const s = { road_class, name, entry, exit, length_m, duration_s, exposure, exposure_status, geometry_start }
    const last = out.at(-1)
    if (last && last.name === name && levelOf(last, 1) === levelOf(s, 1)) {
      Object.assign(last, { exit, length_m: last.length_m + length_m, duration_s: last.duration_s + duration_s, exposure: last.exposure + exposure })
    } else out.push(s)
  }
  return out
}

async function record(name) {
  const at = name === 'window' ? undefined : `${SAMPLE_TRIP.date}T${name.slice(0, 2)}:${name.slice(2)}:00+05:30`
  const body = { ...buildRequest(SAMPLE_TRIP, at), exposure: { patches } }
  const response = await fetch(`${api}/api/v1/optimize-route`, {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify(body),
  })
  const answer = await response.json()
  if (!response.ok || answer.status !== 'ok') throw new Error(`${name}: ${JSON.stringify(answer).slice(0, 300)}`)
  for (const route of answer.routes) {
    route.geometry = route.geometry.map((p) => p.map((v) => Number(v.toFixed(5))))
    route.segments = merge(route.segments)
  }
  await writeFile(`tests/fixtures/${name}.json`, JSON.stringify(answer))
  console.log(name, answer.routes.map((r) => `${r.roles.join('+')} ${Math.round(r.drive_s / 60)} min, exposure ${Math.round(r.exposure.value)}`).join(' | '))
}

// The server plans two trips at a time.
const queue = [...names]
await Promise.all([0, 1].map(async () => { for (let n = queue.shift(); n; n = queue.shift()) await record(n) }))
await vite.close()
