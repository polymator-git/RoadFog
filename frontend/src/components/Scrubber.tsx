import type { KeyboardEvent, PointerEvent, ReactNode } from 'react'

interface Props {
  min: number
  max: number
  /** One arrow key press; Page keys move six. */
  step: number
  value: number
  onChange: (value: number) => void
  label: string
  valueText: string
  className?: string
  children: ReactNode
}

/** A chart that is also a slider: press or drag anywhere on it, or use the arrow keys. */
export function Scrubber({ min, max, step, value, onChange, label, valueText, className, children }: Props) {
  const clamp = (x: number) => Math.min(max, Math.max(min, x))
  const at = (event: PointerEvent<HTMLDivElement>) => {
    const box = event.currentTarget.getBoundingClientRect()
    onChange(clamp(min + ((event.clientX - box.left) / box.width) * (max - min)))
  }
  const onKeyDown = (event: KeyboardEvent) => {
    const moves: Record<string, number> = {
      ArrowRight: value + step, ArrowUp: value + step, ArrowLeft: value - step, ArrowDown: value - step,
      PageUp: value + step * 6, PageDown: value - step * 6, Home: min, End: max,
    }
    if (!(event.key in moves)) return
    event.preventDefault()
    onChange(clamp(moves[event.key]))
  }
  return (
    <div
      className={className}
      data-own-gesture
      role="slider"
      tabIndex={0}
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={value}
      aria-valuetext={valueText}
      style={{ touchAction: 'pan-y', cursor: 'ew-resize' }}
      onPointerDown={(event) => {
        if (event.button !== 0) return
        event.currentTarget.setPointerCapture(event.pointerId)
        at(event)
      }}
      onPointerMove={(event) => {
        if (event.currentTarget.hasPointerCapture(event.pointerId)) at(event)
      }}
      onKeyDown={onKeyDown}
    >
      {children}
    </div>
  )
}
