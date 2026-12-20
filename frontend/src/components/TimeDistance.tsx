import { useEffect, useMemo, useRef } from 'react'
import { useDesign } from '../design/useDesign'
import { momentAt, routeProfile, routeRaster, type FogField } from '../lib/fogField'
import { LEVEL_LABEL, type RouteView } from '../lib/journey'
import { nearestPlace } from '../lib/places'
import { conditionAt } from '../lib/playback'
import { clockOf, regionIso } from '../lib/time'
import { useForecastTime, useJourney } from '../state/journeyContext'
import { Scrubber } from './Scrubber'

const COLUMNS = 180
const ROWS = 90
const HOUR = 3_600_000
/** Offset from UTC, so ticks fall on whole local hours. */
const INDIA = 5.5 * HOUR

/** Towns the route passes, spaced so their names do not collide. */
function milestones(route: RouteView): { name: string; share: number }[] {
  const profile = routeProfile(route.api)
  const found: { name: string; share: number }[] = []
  for (let i = 0; i < profile.length; i += 8) {
    const share = profile[i].m / route.api.length_m
    if (share < 0.16 || share > 0.84) continue
    if (found.length > 0 && share - found[found.length - 1].share < 0.2) continue
    const place = nearestPlace(profile[i], 7000)
    if (place && !found.some((x) => x.name === place.name)) found.push({ name: place.name, share })
  }
  return found
}

/** The fog field along the road: time runs right, distance runs up. */
function FieldImage({ route, field, from, to }: { route: RouteView; field: FogField; from: number; to: number }) {
  const { fog } = useDesign()
  const canvas = useRef<HTMLCanvasElement>(null)
  const { line } = route
  const raster = useMemo(
    () => routeRaster(route, field, from, to, COLUMNS, ROWS),
    // The fog on this road does not depend on when it is driven.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [line, field, from, to],
  )
  useEffect(() => {
    const context = canvas.current?.getContext('2d')
    if (!context) return
    const image = context.createImageData(COLUMNS, ROWS)
    const [r, g, b] = [1, 3, 5].map((i) => parseInt(fog.haze.slice(i, i + 2), 16))
    raster.forEach((intensity, i) => {
      const row = ROWS - 1 - Math.floor(i / COLUMNS)
      const at = (row * COLUMNS + (i % COLUMNS)) * 4
      image.data.set([r, g, b, Math.min(1, intensity) * 215], at)
    })
    context.putImageData(image, 0, 0)
  }, [raster, fog.haze])
  return <canvas ref={canvas} width={COLUMNS} height={ROWS} aria-hidden="true" />
}

/** The drive as a line through the fog, coloured by what it meets. */
function DriveLine({ route, from, to }: { route: RouteView; from: number; to: number }) {
  const paths = useMemo(() => {
    const profile = routeProfile(route.api)
    const start = Date.parse(route.api.departure)
    const x = (s: number) => (((start + s * 1000 - from) / (to - from)) * 100).toFixed(2)
    const y = (m: number) => (100 - (m / route.api.length_m) * 100).toFixed(2)
    const step = Math.max(1, Math.floor(profile.length / 240))
    const sparse = profile.filter((_, i) => i % step === 0 || i === profile.length - 1)
    const draw = (points: { s: number; m: number }[]) => points.map((p, i) => `${i ? 'L' : 'M'}${x(p.s)} ${y(p.m)}`).join('')
    return {
      whole: draw(sparse),
      runs: route.stretches
        .filter((run) => run.level !== 'clear')
        .map((run) => ({
          level: run.level,
          d: draw([{ s: run.startS, m: run.startM }, ...sparse.filter((p) => p.s > run.startS && p.s < run.endS), { s: run.endS, m: run.endM }]),
        })),
    }
  }, [route, from, to])
  return (
    <svg viewBox="0 0 100 100" preserveAspectRatio="none" aria-hidden="true">
      <path className="td-case" d={paths.whole} />
      <path className="td-drive" d={paths.whole} />
      {paths.runs.map((run) => (
        <path key={run.d} className="td-run" data-level={run.level} d={run.d} />
      ))}
    </svg>
  )
}

function Cursor({ route, from, to }: { route: RouteView; from: number; to: number }) {
  const { time } = useForecastTime()
  if (time === null) return null
  const seconds = (time - Date.parse(route.api.departure)) / 1000
  const moment = momentAt(route, seconds)
  const left = `${((time - from) / (to - from)) * 100}%`
  return (
    <>
      <span className="td-now" style={{ left }} />
      {moment && <span className="td-vehicle" style={{ left, bottom: `${(moment.metres / route.api.length_m) * 100}%` }} />}
    </>
  )
}

interface Props {
  route: RouteView
  field: FogField | null
  from: number
  to: number
  startName: string
  endName: string
}

/**
 * Time across, distance up. The shaded areas are fog over the road; the line is
 * the drive. Where they cross is what the vehicle meets, and leaving at another
 * time slides the line sideways.
 */
export function TimeDistance({ route, field, from, to, startName, endName }: Props) {
  const { clock, view } = useJourney()
  const { time } = useForecastTime()
  const { line } = route
  // eslint-disable-next-line react-hooks/exhaustive-deps
  const towns = useMemo(() => milestones(route), [line])
  const every = to - from > 6 * HOUR ? 2 * HOUR : HOUR
  const ticks: number[] = []
  for (let t = Math.ceil((from + INDIA) / every) * every - INDIA; t <= to; t += every) ticks.push(t)
  const value = time ?? Date.parse(route.api.departure)
  const { moment, level } = conditionAt(route, view?.forecast, value)
  const left = (t: number) => `${((t - from) / (to - from)) * 100}%`
  return (
    <div className="td">
      <div className="td-places" aria-hidden="true">
        <span style={{ bottom: '100%' }}>{endName}</span>
        {towns.map((town) => (
          <span key={town.name} style={{ bottom: `${town.share * 100}%` }}>
            {town.name}
          </span>
        ))}
        <span style={{ bottom: 0 }}>{startName}</span>
      </div>
      <Scrubber
        className="td-plot"
        min={from}
        max={to}
        step={10 * 60_000}
        value={value}
        onChange={clock.set}
        label="Forecast time"
        valueText={`${clockOf(regionIso(value))}${moment ? `, vehicle ${moment.stretch.near ? `near ${moment.stretch.near.name}` : 'on its way'}, ${LEVEL_LABEL[level]} predicted fog` : ''}`}
      >
        {ticks.map((t) => (
          <i key={t} style={{ left: left(t) }} />
        ))}
        {field && <FieldImage route={route} field={field} from={from} to={to} />}
        <DriveLine route={route} from={from} to={to} />
        <Cursor route={route} from={from} to={to} />
      </Scrubber>
      <div className="td-ticks" aria-hidden="true">
        {ticks.map((t) => (
          <span key={t} style={{ left: left(t) }}>
            {clockOf(regionIso(t))}
          </span>
        ))}
      </div>
    </div>
  )
}
