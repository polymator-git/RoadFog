import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent, type ReactNode } from 'react'
import type { Snap } from '../state/journeyContext'
import './sheet.css'

const ORDER: Snap[] = ['peek', 'half', 'full']

interface Props {
  label: string
  /** `snap` has three positions; `fit` is as tall as what it holds and does not drag. */
  mode: 'snap' | 'fit'
  snap: Snap
  onSnap: (snap: Snap) => void
  /** Height showing above the bottom edge once settled. */
  onHeight: (height: number) => void
  /** All that shows when collapsed. Also a drag handle. */
  header?: ReactNode
  /** Stays at the bottom of the screen while the body scrolls. */
  footer?: ReactNode
  children?: ReactNode
  /** Space kept clear above the fully open sheet. */
  topGap: number
}

/**
 * One sheet for every step, so steps change its height instead of swapping
 * pages. Its edge is published as `--sheet` on the parent while it moves, and
 * the map's controls follow it.
 */
export function BottomSheet({ label, mode, snap, onSnap, onHeight, header, footer, children, topGap }: Props) {
  const sheet = useRef<HTMLElement>(null)
  const head = useRef<HTMLDivElement>(null)
  const body = useRef<HTMLDivElement>(null)
  const inner = useRef<HTMLDivElement>(null)
  const foot = useRef<HTMLDivElement>(null)
  const [size, setSize] = useState({ room: 0, head: 0, inner: 0, foot: 0 })

  useLayoutEffect(() => {
    const parent = sheet.current?.parentElement
    if (!parent) return
    const measure = () =>
      setSize({
        room: parent.clientHeight,
        head: head.current?.offsetHeight ?? 0,
        inner: inner.current?.offsetHeight ?? 0,
        foot: foot.current?.offsetHeight ?? 0,
      })
    const observer = new ResizeObserver(measure)
    for (const element of [parent, head.current, inner.current, foot.current]) if (element) observer.observe(element, { box: 'border-box' })
    return () => observer.disconnect()
  }, [])

  const snapping = mode === 'snap'
  const full = Math.max(size.head, size.room - topGap)
  const peek = Math.min(full, size.head + size.foot)
  const heights: Record<Snap, number> = {
    peek,
    half: Math.min(full, Math.max(peek + 120, Math.round(size.room * 0.56))),
    full,
  }
  const visible = snapping ? heights[snap] : Math.min(full, size.head + size.inner + size.foot)

  useLayoutEffect(() => {
    const parent = sheet.current?.parentElement
    if (visible <= 0 || !parent) return
    parent.style.setProperty('--sheet', `${visible}px`)
    onHeight(visible)
  }, [visible, onHeight])

  const latest = useRef({ heights, visible, full, snap, snapping, onSnap })
  useLayoutEffect(() => {
    latest.current = { heights, visible, full, snap, snapping, onSnap }
  })

  useEffect(() => {
    const element = sheet.current
    const content = body.current
    const parent = element?.parentElement
    if (!element || !content || !parent) return

    let drag: { startY: number; lastY: number; lastT: number; velocity: number; moving: boolean } | null = null
    const begin = (y: number, t: number) => {
      drag = { startY: y, lastY: y, lastT: t, velocity: 0, moving: false }
    }
    const move = (y: number, t: number) => {
      if (!drag) return
      const { heights: h, visible: from, full: top } = latest.current
      if (!drag.moving) {
        drag.moving = true
        parent.dataset.dragging = 'true'
      }
      if (t > drag.lastT) drag.velocity = 0.6 * drag.velocity + (0.4 * (y - drag.lastY)) / (t - drag.lastT)
      drag.lastY = y
      drag.lastT = t
      const wanted = from + drag.startY - y
      // Past either end the sheet resists instead of stopping dead.
      const height = wanted > top ? top + Math.min(14, (wanted - top) * 0.12) : wanted < h.peek ? h.peek - Math.min(24, (h.peek - wanted) * 0.2) : wanted
      element.style.transform = `translateY(${top - height}px)`
      parent.style.setProperty('--sheet', `${height}px`)
    }
    const end = (t: number) => {
      if (!drag) return
      const { startY, lastY, lastT, velocity, moving } = drag
      drag = null
      if (!moving) return
      const { heights: h, visible: from, full: top, snap: was, onSnap: settle } = latest.current
      delete parent.dataset.dragging
      // Aim where the flick would coast to; holding still first cancels it.
      const target = from + startY - lastY - (t - lastT > 80 ? 0 : velocity * 170)
      const next = ORDER.reduce((a, b) => (Math.abs(h[b] - target) < Math.abs(h[a] - target) ? b : a))
      element.style.transform = `translateY(${top - h[next]}px)`
      parent.style.setProperty('--sheet', `${h[next]}px`)
      if (next !== was) settle(next)
      const swallow = (click: MouseEvent) => click.stopPropagation()
      window.addEventListener('click', swallow, { capture: true, once: true })
      setTimeout(() => window.removeEventListener('click', swallow, { capture: true }))
    }

    // Sliders and charts inside the sheet keep their own gestures.
    const ownGesture = (target: EventTarget | null) => (target as Element | null)?.closest('input[type=range], [data-own-gesture]') !== null

    // Touch, anywhere on the sheet. The body only scrolls once the sheet is
    // fully open, and a pull down from its top moves the sheet again.
    let first: { x: number; y: number; decided: boolean } | null = null
    const onTouchStart = (event: TouchEvent) => {
      const touch = event.touches[0]
      first = event.touches.length === 1 && latest.current.snapping && !ownGesture(event.target) ? { x: touch.clientX, y: touch.clientY, decided: false } : null
    }
    const onTouchMove = (event: TouchEvent) => {
      const touch = event.touches[0]
      if (first && !first.decided) {
        const dx = touch.clientX - first.x
        const dy = touch.clientY - first.y
        if (Math.hypot(dx, dy) < 6) return
        const inBody = content.contains(event.target as Node)
        const scrolls = inBody && latest.current.snap === 'full' && (dy < 0 || content.scrollTop > 0)
        if (Math.abs(dx) > Math.abs(dy) || scrolls) {
          first = null
          return
        }
        first.decided = true
        begin(touch.clientY, event.timeStamp)
      }
      if (!drag) return
      event.preventDefault()
      move(touch.clientY, event.timeStamp)
    }
    const onTouchEnd = (event: TouchEvent) => {
      first = null
      end(event.timeStamp)
    }

    // Mouse and pen, from the header.
    const onPointerDown = (event: PointerEvent) => {
      if (event.pointerType === 'touch' || event.button !== 0 || !latest.current.snapping) return
      if (!head.current?.contains(event.target as Node) || ownGesture(event.target)) return
      const startY = event.clientY
      begin(startY, event.timeStamp)
      const onMove = (next: PointerEvent) => {
        if (drag && (drag.moving || Math.abs(next.clientY - startY) > 5)) move(next.clientY, next.timeStamp)
      }
      const onUp = (next: PointerEvent) => {
        window.removeEventListener('pointermove', onMove)
        window.removeEventListener('pointerup', onUp)
        window.removeEventListener('pointercancel', onUp)
        end(next.timeStamp)
      }
      window.addEventListener('pointermove', onMove)
      window.addEventListener('pointerup', onUp)
      window.addEventListener('pointercancel', onUp)
    }

    element.addEventListener('touchstart', onTouchStart, { passive: true })
    element.addEventListener('touchmove', onTouchMove, { passive: false })
    element.addEventListener('touchend', onTouchEnd)
    element.addEventListener('touchcancel', onTouchEnd)
    element.addEventListener('pointerdown', onPointerDown)
    return () => {
      element.removeEventListener('touchstart', onTouchStart)
      element.removeEventListener('touchmove', onTouchMove)
      element.removeEventListener('touchend', onTouchEnd)
      element.removeEventListener('touchcancel', onTouchEnd)
      element.removeEventListener('pointerdown', onPointerDown)
    }
  }, [])

  // A lower sheet shows its top; leave no half-scrolled content behind.
  useEffect(() => {
    if (snap === 'peek') body.current?.scrollTo({ top: 0 })
  }, [snap, mode])

  const step = (by: number) => {
    const next = ORDER[Math.min(2, Math.max(0, ORDER.indexOf(snap) + by))]
    if (next !== snap) onSnap(next)
  }
  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key !== 'ArrowUp' && event.key !== 'ArrowDown') return
    event.preventDefault()
    step(event.key === 'ArrowUp' ? 1 : -1)
  }

  return (
    <>
      <section
        ref={sheet}
        className="sheet"
        data-mode={mode}
        data-snap={snapping ? snap : undefined}
        aria-label={label}
        style={{ height: full, transform: `translateY(${full - visible}px)`, visibility: size.room ? undefined : 'hidden' }}
      >
        <div ref={head} className="sheet-head">
          {snapping && (
            <button
              type="button"
              className="sheet-handle"
              aria-expanded={snap !== 'peek'}
              aria-label={snap === 'full' ? 'Collapse details' : 'Show more details'}
              onClick={() => onSnap(snap === 'peek' ? 'half' : snap === 'half' ? 'full' : 'peek')}
              onKeyDown={onKeyDown}
            >
              <span />
            </button>
          )}
          {header}
        </div>
        <div ref={body} className="sheet-body" inert={snapping && snap === 'peek'} style={{ paddingBottom: full - visible + size.foot }}>
          <div ref={inner}>{children}</div>
        </div>
      </section>
      <div ref={foot} className="sheet-foot" hidden={!footer}>
        {footer}
      </div>
    </>
  )
}
