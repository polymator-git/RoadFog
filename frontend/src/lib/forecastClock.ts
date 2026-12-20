// The forecast time being looked at, kept outside React state: playback moves
// it every frame, and only the parts that show time should follow.

import { clampTo, type Span } from './playback'

export interface ClockState {
  /** Milliseconds since the epoch, or null when nobody is inspecting a time. */
  time: number | null
  playing: boolean
}

/** Playback covers its whole range in this long. */
const PLAY_MS = 22_000

export class ForecastClock {
  private state: ClockState = { time: null, playing: false }
  private listeners = new Set<() => void>()
  private frame = 0

  read = () => this.state

  subscribe = (listener: () => void) => {
    this.listeners.add(listener)
    return () => {
      this.listeners.delete(listener)
    }
  }

  private write(state: ClockState) {
    this.state = state
    this.listeners.forEach((listener) => listener())
  }

  set = (time: number | null) => {
    cancelAnimationFrame(this.frame)
    this.write({ time, playing: false })
  }

  pause = () => this.set(this.state.time)

  /** Moves the ends of the playback, keeping the playhead between them and a running playback running. */
  setRange = (range: Span) => {
    const { time, playing } = this.state
    if (time === null) return
    const at = clampTo(range, time)
    if (playing && at < range.to) {
      this.write({ time: at, playing })
      this.play(range.from, range.to)
    } else if (at !== time || playing) this.set(at)
  }

  play = (from: number, to: number) => {
    cancelAnimationFrame(this.frame)
    const { time } = this.state
    let at = time === null || time < from || time >= to - 1000 ? from : time
    let last: number | null = null
    const step = (now: number) => {
      // A hidden tab stops frames; do not jump when it comes back.
      at += (Math.min(100, last === null ? 0 : now - last) / PLAY_MS) * (to - from)
      last = now
      if (at >= to) {
        this.write({ time: to, playing: false })
        return
      }
      this.write({ time: at, playing: true })
      this.frame = requestAnimationFrame(step)
    }
    this.frame = requestAnimationFrame(step)
  }
}
