import { useEffect, useId, useRef, useState, type KeyboardEvent } from 'react'
import { canSearchOnline, nameOf, searchOnline } from '../lib/geocode'
import { metresBetween, searchPlaces, type Place } from '../lib/places'
import { recentTrips } from '../lib/recent'
import { useJourney, type PickTarget } from '../state/journeyContext'
import { Icon, type IconName } from './Icon'
import './search.css'

type Option =
  | { kind: 'place'; key: string; place: Place; icon: IconName }
  | { kind: 'action'; key: 'here' | 'map'; label: string; icon: IconName }

/** Browsers only offer location on https or localhost. */
const CAN_LOCATE = window.isSecureContext && 'geolocation' in navigator

/** Towns that ship with the app answer at once; the online search adds streets and smaller places. */
function usePlaceSearch(query: string) {
  const [online, setOnline] = useState<{ query: string; places: Place[]; failed: boolean }>({ query: '', places: [], failed: false })
  const asked = query.trim()
  useEffect(() => {
    if (!canSearchOnline || asked.length < 3) return
    const abort = new AbortController()
    const timer = setTimeout(() => {
      searchOnline(asked, abort.signal).then(
        (places) => setOnline({ query: asked, places, failed: false }),
        () => {
          if (!abort.signal.aborted) setOnline({ query: asked, places: [], failed: true })
        },
      )
    }, 280)
    return () => {
      clearTimeout(timer)
      abort.abort()
    }
  }, [asked])
  const local = searchPlaces(asked)
  // While the next answer is on its way, the last one stays, if it still fits.
  const relevant = asked.length >= 3 && online.query !== '' && asked.toLowerCase().startsWith(online.query.toLowerCase().slice(0, 3))
  const extra = relevant ? online.places.filter(
        (p, i, all) =>
          !local.some((l) => l.name === p.name && (l.area === p.area || metresBetween(l, p) < 15_000)) &&
          all.findIndex((x) => x.name === p.name && x.area === p.area) === i,
      ) : []
  return {
    places: [...local, ...extra].slice(0, 8),
    waiting: canSearchOnline && asked.length >= 3 && online.query !== asked,
    failed: online.failed && online.query === asked,
  }
}

const LABELS: Record<PickTarget, string> = { origin: 'From', destination: 'To' }

export function SearchScreen() {
  const { form, target, go, back, update, setPlace } = useJourney()
  const [query, setQuery] = useState<string | null>(null)
  const [active, setActive] = useState(0)
  const [problem, setProblem] = useState<string | null>(null)
  const [locating, setLocating] = useState(false)
  const id = useId()
  const inputs = { origin: useRef<HTMLInputElement>(null), destination: useRef<HTMLInputElement>(null) }
  const { places, waiting, failed } = usePlaceSearch(query ?? '')
  const typed = (query ?? '').trim() !== ''

  const targetInput = inputs[target]
  useEffect(() => {
    targetInput.current?.focus()
    targetInput.current?.select()
  }, [targetInput])

  const recents = typed
    ? []
    : recentTrips()
        .flatMap((trip) => [trip.destination, trip.origin])
        .filter((p, i, all) => all.findIndex((x) => x.name === p.name) === i)
        .slice(0, 3)
  const options: Option[] = [
    ...(typed
      ? []
      : [
          ...(CAN_LOCATE ? [{ kind: 'action', key: 'here', label: locating ? 'Finding you…' : 'Use my location', icon: 'locate' } as const] : []),
          { kind: 'action', key: 'map', label: 'Choose on the map', icon: 'pin' } as const,
        ]),
    ...recents.map((place): Option => ({ kind: 'place', key: `recent-${place.name}`, place, icon: 'clock' })),
    ...places.filter((p) => !recents.some((r) => r.name === p.name)).map((place): Option => ({ kind: 'place', key: `${place.name}-${place.lat}-${place.lon}`, place, icon: 'pin' })),
  ]

  const choose = (option: Option) => {
    setProblem(null)
    if (option.kind === 'place') {
      setQuery(null)
      setActive(0)
      setPlace(target, option.place)
    } else if (option.key === 'map') {
      go('pick', target)
    } else {
      setLocating(true)
      navigator.geolocation.getCurrentPosition(
        async ({ coords }) => {
          const at = { lat: coords.latitude, lon: coords.longitude }
          const place = await nameOf(at)
          setLocating(false)
          setQuery(null)
          setPlace(target, { ...place, name: 'My location', area: place.name })
        },
        () => {
          setLocating(false)
          setProblem('Your location is not available. Search for a place, or choose it on the map.')
        },
        { timeout: 10_000 },
      )
    }
  }

  const onKeyDown = (event: KeyboardEvent) => {
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault()
      setActive((i) => (i + (event.key === 'ArrowDown' ? 1 : options.length - 1)) % Math.max(1, options.length))
    } else if (event.key === 'Enter') {
      event.preventDefault()
      const option = options[active] ?? options[0]
      if (option) choose(option)
    } else if (event.key === 'Escape') {
      if (query !== null) setQuery(null)
      else back()
    }
  }

  const field = (which: PickTarget) => (
    <div className="search-field" data-active={which === target}>
      <label htmlFor={`${id}-${which}`}>{LABELS[which]}</label>
      <input
        ref={inputs[which]}
        id={`${id}-${which}`}
        role="combobox"
        aria-expanded={which === target}
        aria-controls={`${id}-list`}
        aria-autocomplete="list"
        aria-activedescendant={which === target && options.length > 0 ? `${id}-${active}` : undefined}
        autoComplete="off"
        autoCorrect="off"
        spellCheck={false}
        enterKeyHint="search"
        placeholder={which === 'origin' ? 'Starting point' : 'Where to?'}
        value={which === target && query !== null ? query : (form[which]?.name ?? '')}
        onFocus={(event) => {
          if (which !== target) {
            setQuery(null)
            setActive(0)
            go('search', which)
          }
          event.target.select()
        }}
        onChange={(event) => {
          setQuery(event.target.value)
          setActive(0)
        }}
        onKeyDown={onKeyDown}
      />
      {which === target && (query ?? form[which]?.name) && (
        <button
          type="button"
          className="icon-button"
          aria-label={`Clear ${LABELS[which].toLowerCase()}`}
          onClick={() => {
            setQuery('')
            update({ [which]: null })
            inputs[which].current?.focus()
          }}
        >
          <Icon name="close" />
        </button>
      )}
    </div>
  )

  return (
    <div className="search">
      <div className="search-head">
        <button type="button" className="icon-button" aria-label="Back" onClick={back}>
          <Icon name="back" />
        </button>
        <div className="search-fields">
          {field('origin')}
          {field('destination')}
        </div>
        <button
          type="button"
          className="icon-button"
          aria-label="Swap start and destination"
          disabled={!form.origin && !form.destination}
          onClick={() => {
            setQuery(null)
            update({ origin: form.destination, destination: form.origin })
          }}
        >
          <Icon name="swap" />
        </button>
      </div>
      {problem && (
        <p className="search-note" role="alert">
          {problem}
        </p>
      )}
      <ul className="search-list" id={`${id}-list`} role="listbox" aria-label={`Suggestions for ${LABELS[target].toLowerCase()}`}>
        {options.map((option, i) => (
          <li
            key={option.key}
            id={`${id}-${i}`}
            role="option"
            aria-selected={i === active}
            onPointerDown={(event) => event.preventDefault()}
            onPointerMove={() => setActive(i)}
            onClick={() => choose(option)}
          >
            <Icon name={option.icon} />
            <span>
              <b>{option.kind === 'place' ? option.place.name : option.label}</b>
              {option.kind === 'place' && option.place.area && <small>{option.place.area}</small>}
            </span>
          </li>
        ))}
      </ul>
      <p className="search-note" role="status">
        {waiting
          ? 'Searching…'
          : failed
            ? 'Online search is not answering, so only larger towns are listed. You can also choose on the map.'
            : typed && options.length === 0
              ? 'Nothing found in Northern India. Try another spelling, or clear the search to choose on the map.'
              : ''}
      </p>
    </div>
  )
}
