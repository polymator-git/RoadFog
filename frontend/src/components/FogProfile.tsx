import { useMemo, useState, type PointerEvent } from 'react'
import type { ApiRoute } from '../api/types'
import { fogAheadText, fogProfile, nextFog, type ProfilePoint } from '../lib/fogProfile'
import { clockSince, distance, plusSeconds } from '../lib/time'
import { BANDS, LEVEL_LABEL, metresText } from '../lib/visibility'
import './profile.css'

// Visibility along the route against distance, at the time each part is driven.
// The axis is logarithmic, as the bands are: 1 km to 500 m matters as much as
// 200 m to 100 m. Simulated or station-model fog without a visibility is drawn
// as its fog intensity (0 to 3) instead, and says so.

/** A little above the 20 km a forecast reaches, so clear air is a line, not the frame. */
const TOP_M = 40_000
const BOTTOM_M = 20
const logShare = (m: number) => (Math.log10(TOP_M) - Math.log10(Math.min(TOP_M, Math.max(BOTTOM_M, m)))) / (Math.log10(TOP_M) - Math.log10(BOTTOM_M))
const MAX_RATE = 3

interface Scale {
  kind: 'visibility' | 'intensity'
  /** 0 at the top of the plot, 1 at the bottom: lower is worse. */
  y: (p: ProfilePoint) => number | null
  ticks: { at: number; label: string }[]
}

function scaleFor(profile: ProfilePoint[]): Scale {
  if (profile.some((p) => p.visibilityM !== null)) {
    return {
      kind: 'visibility',
      y: (p) => (p.visibilityM === null ? null : logShare(p.visibilityM)),
      ticks: [[20_000, '20 km'], [1000, '1 km'], [200, '200 m'], [50, '50 m']].map(([m, label]) => ({ at: logShare(Number(m)), label: String(label) })),
    }
  }
  return {
    kind: 'intensity',
    y: (p) => (p.rate === null ? null : 1 - Math.min(1, p.rate / MAX_RATE)),
    ticks: [0, 1, 2, 3].map((r) => ({ at: 1 - r / MAX_RATE, label: String(r) })),
  }
}

/** Band zones behind a visibility plot, so a drop reads as a move into the next band. */
const ZONES = BANDS.map((band, i) => ({
  id: band.id,
  from: logShare(i === 0 ? TOP_M : band.belowM),
  to: logShare(BANDS[i + 1]?.belowM ?? BOTTOM_M),
}))

export function FogProfile({ route }: { route: ApiRoute }) {
  const profile = useMemo(() => fogProfile(route), [route])
  const scale = useMemo(() => scaleFor(profile), [profile])
  const [hover, setHover] = useState<number | null>(null)
  const total = route.length_m || 1
  if (profile.length === 0) return null
  const ahead = nextFog(profile)

  const x = (m: number) => (m / total) * 100
  // A step line, broken where there is no forecast.
  const path = profile
    .map((p, i) => {
      const y = scale.y(p)
      if (y === null) return ''
      const prev = profile[i - 1]
      const joined = prev && scale.y(prev) !== null
      return `${joined ? 'L' : 'M'}${x(p.startM).toFixed(2)} ${(y * 100).toFixed(2)}H${x(p.endM).toFixed(2)}`
    })
    .join('')
  const at = hover === null ? null : profile.find((p) => p.endM >= hover) ?? profile.at(-1)!
  const move = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect()
    setHover(Math.min(1, Math.max(0, (event.clientX - box.left) / box.width)) * total)
  }

  return (
    <figure className="profile">
      <figcaption>
        <b>{scale.kind === 'visibility' ? 'Visibility along the route' : 'Fog intensity along the route'}</b>
        <span>{fogAheadText(ahead)}.</span>
      </figcaption>
      <div className="profile-body">
        <div className="profile-ticks" aria-hidden="true">
          {scale.ticks.map((t) => (
            <span key={t.label} style={{ top: `${t.at * 100}%` }}>
              {t.label}
            </span>
          ))}
        </div>
        <div className="profile-plot" onPointerMove={move} onPointerLeave={() => setHover(null)} aria-hidden="true">
          <svg viewBox="0 0 100 100" preserveAspectRatio="none">
            {scale.kind === 'visibility' &&
              ZONES.map((z) => <rect key={z.id} className="profile-zone" data-level={z.id} x={0} width={100} y={z.from * 100} height={(z.to - z.from) * 100} />)}
            {profile
              .filter((p) => p.level === 'unknown')
              .map((p) => (
                <rect key={p.startM} className="profile-unknown" x={x(p.startM)} width={x(p.endM) - x(p.startM)} y={0} height={100} />
              ))}
            <path className="profile-line" d={path} />
            {at && <line className="profile-cross" x1={x(hover!)} x2={x(hover!)} y1={0} y2={100} />}
          </svg>
          <div className="profile-ribbon">
            {profile.map((p) => (
              <span key={p.startM} data-level={p.level} style={{ left: `${x(p.startM)}%`, width: `${x(p.endM) - x(p.startM)}%` }} />
            ))}
          </div>
          {at && (
            <div className="profile-tip" style={x(hover!) > 50 ? { right: `${102 - x(hover!)}%` } : { left: `${x(hover!) + 2}%` }}>
              <b>{at.level === 'unknown' ? 'No forecast' : LEVEL_LABEL[at.level]}</b>
              <span>
                {distance(hover!)} · {clockSince(route.departure, plusSeconds(route.departure, at.startS))}
              </span>
              {at.visibilityM !== null && <span>Visibility {metresText(at.visibilityM)}</span>}
              {at.rate !== null && <span>Fog intensity {at.rate.toFixed(2)}</span>}
            </div>
          )}
        </div>
      </div>
      <div className="profile-axis" aria-hidden="true">
        <span>Start</span>
        <span>{distance(total / 2)}</span>
        <span>{distance(total)}</span>
      </div>
    </figure>
  )
}
