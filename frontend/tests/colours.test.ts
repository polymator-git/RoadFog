import { describe, expect, it } from 'vitest'
import { DESIGNS } from '../src/design/tokens'

const luminance = (hex: string) => {
  const [r, g, b] = [1, 3, 5].map((i) => {
    const c = parseInt(hex.slice(i, i + 2), 16) / 255
    return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4
  })
  return 0.2126 * r + 0.7152 * g + 0.0722 * b
}
const contrast = (a: string, b: string) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (hi + 0.05) / (lo + 0.05)
}

describe.each(Object.values(DESIGNS))('$theme', ({ theme, colors: c, fog }) => {
  it.each([
    ['text', c.ink, c.surface], ['text on fields', c.ink, c.surface2], ['text on selection', c.ink, c.tint],
    ['quiet text', c.ink2, c.surface], ['quiet text on fields', c.ink2, c.surface2],
    ['button', c.accentInk, c.accent], ['accent text', c.accentText, c.surface], ['accent text on selection', c.accentText, c.tint], ['map names', c.mapLabel, c.land],
    ['route label', theme === 'dark' ? c.routeCase : '#ffffff', c.route],
  ])('%s is readable', (_, ink, ground) => expect(contrast(ink, ground)).toBeGreaterThanOrEqual(4.5))
  it('the route stands out from the map', () => expect(contrast(c.route, c.land)).toBeGreaterThanOrEqual(3))
  it('fog bands darken step by step, so they never depend on hue alone', () => {
    const steps = [fog.shallow, fog.moderate, fog.dense, fog.very_dense].map(luminance)
    for (let i = 1; i < steps.length; i++) expect(steps[i - 1] - steps[i]).toBeGreaterThan(0.05)
  })
})
