// Design tokens. applyTokens() publishes everything as CSS variables, and the
// map reads the same colours for its paint.

export type Theme = 'light' | 'dark'

export interface Colors {
  surface: string
  surface2: string
  ink: string
  ink2: string
  line: string
  accent: string
  accentInk: string
  /** The accent as text on a surface: figures and links, one step under a filled button. */
  accentText: string
  /** Selected and pressed fills that are quieter than the accent. */
  tint: string
  land: string
  urban: string
  green: string
  water: string
  road: string
  roadMajor: string
  mapLine: string
  mapLabel: string
  /** The chosen route where no fog is predicted, and its outline. */
  route: string
  routeCase: string
  /** Routes not chosen. */
  alt: string
  altCase: string
}

/**
 * Predicted visibility on the road, by band of the visibility scale (lib/visibility.ts),
 * like a traffic map: green where visibility is 1 km or more, then yellow,
 * orange, red and dark red. The fog bands also step in lightness, and in width
 * on the map, so they never depend on hue alone. `haze` is the fog area itself.
 */
export interface FogRamp {
  clear: string
  shallow: string
  moderate: string
  dense: string
  very_dense: string
  unknown: string
  haze: string
  /** The cloud layer: cooler and bluer than the haze, so the two stay apart where they overlap. */
  cloud: string
}

export interface Design {
  theme: Theme
  colors: Colors
  fog: FogRamp
}

/** Slate and navy map, vivid blue route, traffic-light visibility. */
export const DESIGNS: Record<Theme, Design> = {
  light: {
    theme: 'light',
    colors: {
      surface: '#ffffff', surface2: '#f1f4f8', ink: '#131c2b', ink2: '#526074', line: '#d9e0e9',
      accent: '#1763e6', accentInk: '#ffffff', accentText: '#155ad2', tint: '#e2ecfd',
      land: '#f2f4f6', urban: '#e8ebef', green: '#dfeae2', water: '#c3d9ea', road: '#ffffff', roadMajor: '#cdd5df', mapLine: '#b3bdca', mapLabel: '#46546a',
      route: '#1c6cf5', routeCase: '#0a3a94', alt: '#a3b7d4', altCase: '#7089ac',
    },
    fog: {
      clear: '#2e9e48', shallow: '#f2c230', moderate: '#f08a24', dense: '#d7301f', very_dense: '#7f0000',
      unknown: '#8894a5', haze: '#56677f', cloud: '#7fb0dd',
    },
  },
  dark: {
    theme: 'dark',
    colors: {
      surface: '#131c29', surface2: '#1d2938', ink: '#eff4fa', ink2: '#a3b3c8', line: '#2d3b4e',
      accent: '#5c9bff', accentInk: '#06152e', accentText: '#82b3ff', tint: '#1e3a66',
      land: '#1a2433', urban: '#202c3d', green: '#1c2e34', water: '#0e1927', road: '#2b394c', roadMajor: '#43546b', mapLine: '#4c5d76', mapLabel: '#aebdd1',
      route: '#4f94ff', routeCase: '#071225', alt: '#7a90b5', altCase: '#0c1522',
    },
    fog: {
      clear: '#3fb95c', shallow: '#f5cb3d', moderate: '#ff9a3c', dense: '#f2452e', very_dense: '#c2102b',
      unknown: '#8190a5', haze: '#dbe7f5', cloud: '#6f93c9',
    },
  },
}

const kebab = (name: string) => name.replace(/[A-Z]/g, (c) => `-${c.toLowerCase()}`)

/** Type, spacing and shape are the same in both themes and live in base.css. */
export function applyTokens(root: HTMLElement, { theme, colors, fog }: Design) {
  for (const [name, value] of Object.entries(colors)) root.style.setProperty(`--${kebab(name)}`, value)
  for (const [name, value] of Object.entries(fog)) root.style.setProperty(`--fog-${name}`, value)
  root.style.setProperty('--route-ink', theme === 'dark' ? colors.routeCase : '#ffffff')
  root.style.colorScheme = theme
  root.dataset.theme = theme
}
