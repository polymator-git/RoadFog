import { createContext, useContext, useLayoutEffect, useSyncExternalStore } from 'react'
import { applyTokens, DESIGNS, type Design } from './tokens'

const darkQuery = window.matchMedia('(prefers-color-scheme: dark)')

function subscribe(onChange: () => void) {
  darkQuery.addEventListener('change', onChange)
  return () => darkQuery.removeEventListener('change', onChange)
}

/** Follows the system theme, publishes it as CSS variables and returns it for the map. */
export function useSystemDesign(): Design {
  const design = useSyncExternalStore(subscribe, () => DESIGNS[darkQuery.matches ? 'dark' : 'light'])
  useLayoutEffect(() => applyTokens(document.documentElement, design), [design])
  return design
}

export const DesignContext = createContext<Design | null>(null)

export function useDesign(): Design {
  const value = useContext(DesignContext)
  if (!value) throw new Error('useDesign needs a DesignContext')
  return value
}
