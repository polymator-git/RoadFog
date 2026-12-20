import type { ReactNode } from 'react'

// One drawn set: 24 px grid, 1.75 stroke, round joins.
const PATHS = {
  swap: <path d="M7 4v15m0 0-3.5-3.5M7 19l3.5-3.5M17 20V5m0 0-3.5 3.5M17 5l3.5 3.5" />,
  locate: (
    <>
      <circle cx="12" cy="12" r="6.5" />
      <path d="M12 2.5v3m0 13v3M2.5 12h3m13 0h3" />
    </>
  ),
  pin: (
    <>
      <path d="M12 21s-6.5-5.6-6.5-11a6.5 6.5 0 0 1 13 0c0 5.4-6.5 11-6.5 11Z" />
      <circle cx="12" cy="10" r="2.2" />
    </>
  ),
  close: <path d="m6 6 12 12M18 6 6 18" />,
  down: <path d="m6 9.5 6 6 6-6" />,
  back: <path d="m14.5 6-6 6 6 6" />,
  alert: <path d="M12 4 2.8 19.5h18.4L12 4Zm0 6v4.5m0 2.4v.1" />,
  frame: <path d="M4 9V4h5m6 0h5v5m0 6v5h-5m-6 0H4v-5" />,
  right: <path d="m9.5 6 6 6-6 6" />,
  plus: <path d="M12 5.5v13M5.5 12h13" />,
  minus: <path d="M5.5 12h13" />,
  search: (
    <>
      <circle cx="10.8" cy="10.8" r="6.3" />
      <path d="m15.5 15.5 4.7 4.7" />
    </>
  ),
  clock: (
    <>
      <circle cx="12" cy="12" r="8.5" />
      <path d="M12 7.2V12l3.2 2" />
    </>
  ),
  layers: <path d="m12 3.8 8.5 4.4-8.5 4.4-8.5-4.4L12 3.8ZM3.5 12.2l8.5 4.4 8.5-4.4M3.5 16.2l8.5 4.4 8.5-4.4" />,
  tune: (
    <>
      <path d="M4 8h8m5 0h3M4 16h3m5 0h8" />
      <circle cx="14.5" cy="8" r="2.4" />
      <circle cx="9.5" cy="16" r="2.4" />
    </>
  ),
  play: <path d="M8 5.2v13.6L19 12 8 5.2Z" fill="currentColor" />,
  pause: <path d="M8.5 5.5v13m7-13v13" strokeWidth="3.4" />,
  car: <path d="M4 16.5v-4l2-5.2A2 2 0 0 1 7.9 6h8.2A2 2 0 0 1 18 7.3l2 5.2v4M4 12.5h16M3.8 16.5h16.4M6 16.5v2m12-2v2M7.2 14.5h.1m9.4 0h.1" />,
  bike: (
    <>
      <circle cx="5.8" cy="15.8" r="3.2" />
      <circle cx="18.2" cy="15.8" r="3.2" />
      <path d="M5.8 15.8 9 11h5.5l3.7 4.8M14.5 11 12.8 7.5H15M7 11h2" />
    </>
  ),
  bus: <path d="M5 17V6.5A1.8 1.8 0 0 1 6.8 4.7h10.4A1.8 1.8 0 0 1 19 6.5V17H5Zm0-5h14M7.5 17v2m9-2v2M8 14.5h.1m7.8 0h.1" />,
  truck: (
    <>
      <path d="M2.8 16.5V6.5h10.7v10M13.5 10h4l3.2 3.5v3h-1.5m-5.7 0h-3.7m-4.3 0H2.8" />
      <circle cx="7.6" cy="17" r="2" />
      <circle cx="17.2" cy="17" r="2" />
    </>
  ),
  destination: (
    <>
      <path d="M12 23.5C7.7 18.5 4 14.6 4 9.7a8 8 0 0 1 16 0c0 4.9-3.7 8.8-8 13.8Z" fill="currentColor" stroke="var(--pin-ink, transparent)" strokeWidth="1.2" />
      <path d="M8.9 13V9.3a3.1 3.1 0 0 1 6.2 0V13Z" fill="var(--pin-ink, var(--surface))" stroke="none" />
    </>
  ),
  /** A cloud, crossed out. */
  clear: <path d="M9.5 6.3a5.2 5.2 0 0 1 7.7 3.9 3.9 3.9 0 0 1 2.6 6M16 18H7.2a4.3 4.3 0 0 1-.7-8.5M4.5 4l15.5 16" strokeWidth="2.2" />,
  share: (
    <>
      <circle cx="17.5" cy="5.8" r="2.3" />
      <circle cx="6.5" cy="12" r="2.3" />
      <circle cx="17.5" cy="18.2" r="2.3" />
      <path d="m8.6 10.9 6.8-3.9M8.6 13.1l6.8 3.9" />
    </>
  ),
  fog: <path d="M4 7.5h11m3 0h2M4 12h3m3 0h10M4 16.5h9m3 0h4" />,
  check: <path d="m5 12.5 4.5 4.5L19 7" />,
  stone: (
    <>
      <path d="M5 21V10a7 7 0 0 1 14 0v11H5Z" fill="var(--stone-face, none)" />
      <path d="M5 11v-1a7 7 0 0 1 14 0v1H5Z" fill="var(--stone-cap, none)" />
    </>
  ),
} satisfies Record<string, ReactNode>

export type IconName = keyof typeof PATHS

export function Icon({ name, className }: { name: IconName; className?: string }) {
  return (
    <svg
      className={className ? `icon ${className}` : 'icon'}
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      {PATHS[name]}
    </svg>
  )
}
