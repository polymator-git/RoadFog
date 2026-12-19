// API times carry the region's own offset (Asia/Kolkata), so the clock time to
// show is the one written in the string, whatever zone the phone is in.

export const REGION_OFFSET = '+05:30'
const OFFSET_MS = 5.5 * 3_600_000

export const dateOf = (iso: string) => iso.slice(0, 10)
export const clockOf = (iso: string) => iso.slice(11, 16)

/** The clock at ``iso`` on a trip that left at ``departure``, with the days passed: "06:15 +1 day". */
export function clockSince(departure: string, iso: string): string {
  const days = Math.round((Date.parse(dateOf(iso)) - Date.parse(dateOf(departure))) / 86_400_000)
  return days > 0 ? `${clockOf(iso)} +${days} day${days > 1 ? 's' : ''}` : clockOf(iso)
}

export const toRegionIso = (date: string, time: string) => `${date}T${time}:00${REGION_OFFSET}`

export function regionIso(ms: number): string {
  return new Date(ms + OFFSET_MS).toISOString().slice(0, 19) + REGION_OFFSET
}

export function addDays(date: string, days: number): string {
  return new Date(Date.parse(`${date}T00:00:00Z`) + days * 86_400_000).toISOString().slice(0, 10)
}

export const plusSeconds = (iso: string, seconds: number) => regionIso(Date.parse(iso) + seconds * 1000)

export function dayLabel(date: string): string {
  return new Date(`${date}T00:00:00Z`).toLocaleDateString('en-IN', {
    weekday: 'short',
    day: 'numeric',
    month: 'short',
    timeZone: 'UTC',
  })
}

/** "4 h 19 min", "43 min", "under 1 min". */
export function duration(seconds: number): string {
  const minutes = Math.round(Math.abs(seconds) / 60)
  if (minutes === 0) return seconds === 0 ? '0 min' : 'under 1 min'
  const h = Math.floor(minutes / 60)
  const m = minutes % 60
  if (h === 0) return `${m} min`
  return m === 0 ? `${h} h` : `${h} h ${m} min`
}

/** Compact clock-style duration for tight columns: "4:19 h", "43 min". */
export function shortDuration(seconds: number): string {
  const minutes = Math.round(seconds / 60)
  if (minutes < 60) return `${minutes} min`
  return `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, '0')} h`
}

export function distance(metres: number): string {
  const km = metres / 1000
  return `${km < 0.05 ? 0 : km < 10 ? km.toFixed(1) : Math.round(km)} km`
}

export const signed = (value: number, text: string) => (value > 0 ? `+${text}` : value < 0 ? `−${text}` : text)
