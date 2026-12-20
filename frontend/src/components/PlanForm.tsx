import { useId, useState } from 'react'
import { preferenceText, vehicleOf } from '../lib/describe'
import { addDays, dateOf, dayLabel, regionIso } from '../lib/time'
import { DETOURS, hasSize, isComplete, PRIORITIES, useJourney, VEHICLES, WAITING, type PickTarget, type When } from '../state/journeyContext'
import { Choice } from './Choice'
import { Icon } from './Icon'
import './fields.css'

export function WhenFields() {
  const { form, update } = useJourney()
  const id = useId()
  const [today] = useState(() => dateOf(regionIso(Date.now())))
  const days = [today, addDays(today, 1)]
  const nextDay = form.when === 'flexible' && form.earliest !== '' && form.latest !== '' && form.latest <= form.earliest
  return (
    <div className="when">
      <Choice<When>
        legend="When are you leaving?"
        options={[
          { value: 'now', label: 'Now' },
          { value: 'at', label: 'Set time' },
          { value: 'flexible', label: 'Flexible' },
        ]}
        value={form.when}
        onChange={(when) => update({ when })}
      />
      {form.when !== 'now' && (
        <div className="when-times" data-flexible={form.when === 'flexible'}>
          <div className="field">
            <label htmlFor={`${id}-date`}>{form.date === days[0] ? 'Today' : form.date === days[1] ? 'Tomorrow' : form.date ? dayLabel(form.date).split(',')[0] : 'Date'}</label>
            <input id={`${id}-date`} type="date" value={form.date} onChange={(e) => update({ date: e.target.value })} />
          </div>
          <div className="field">
            <label htmlFor={`${id}-from`}>{form.when === 'flexible' ? 'Earliest' : 'Leave at'}</label>
            <input id={`${id}-from`} type="time" value={form.earliest} onChange={(e) => update({ earliest: e.target.value })} />
          </div>
          {form.when === 'flexible' && (
            <div className="field">
              <label htmlFor={`${id}-to`}>Latest</label>
              <input id={`${id}-to`} type="time" value={form.latest} onChange={(e) => update({ latest: e.target.value })} />
            </div>
          )}
        </div>
      )}
      {form.when === 'flexible' && <p className="quiet">{nextDay ? 'Latest is on the next day. ' : ''}FogRoute finds the best time to leave in this range.</p>}
    </div>
  )
}

function VehicleField() {
  const { form, update } = useJourney()
  return (
    <div className="vehicles">
      <Choice
        legend="Vehicle"
        options={VEHICLES.map((v) => ({ value: v.mode, label: v.label, icon: <Icon name={v.icon} /> }))}
        value={form.vehicle}
        onChange={(vehicle) => update({ vehicle })}
      />
    </div>
  )
}

const SIZES = [
  { key: 'height_m', label: 'Height, m', max: 10 },
  { key: 'width_m', label: 'Width, m', max: 10 },
  { key: 'length_m', label: 'Length, m', max: 50 },
  { key: 'weight_t', label: 'Weight, t', max: 100 },
] as const

function PriorityField() {
  const { form, update } = useJourney()
  const id = useId()
  return (
    <div className="field priority">
      <label htmlFor={id}>What matters more</label>
      <input
        id={id}
        type="range"
        min={0}
        max={PRIORITIES.length - 1}
        step={1}
        value={form.priority}
        aria-valuetext={PRIORITIES[form.priority].label}
        onChange={(e) => update({ priority: Number(e.target.value) })}
      />
      <div className="priority-ends" aria-hidden="true">
        <span>Less time</span>
        <span>Less fog</span>
      </div>
      <output htmlFor={id}>{PRIORITIES[form.priority].label}</output>
    </div>
  )
}

/** Everything with a sensible default, folded behind a line that says what it is set to. */
export function Preferences() {
  const { form, update } = useJourney()
  const [open, setOpen] = useState(false)
  const id = useId()
  return (
    <div className="preferences">
      <button type="button" className="preferences-toggle" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)}>
        <Icon name="tune" />
        <span>
          <b>Route preferences</b>
          <small>{`${vehicleOf(form).label}, ${preferenceText(form).replace(/^./, (c) => c.toLowerCase())}`}</small>
        </span>
        <Icon name="down" />
      </button>
      <div id={id} className="preferences-body" hidden={!open}>
        <VehicleField />
        <PriorityField />
        <Choice
          legend="Extra driving you would accept"
          options={[...new Set([...DETOURS, form.detourMinutes])].map((m) => ({ value: m, label: `${m} min` }))}
          value={form.detourMinutes}
          onChange={(detourMinutes) => update({ detourMinutes })}
        />
        {form.when === 'flexible' && (
          <Choice
            legend="Leaving later to avoid fog"
            options={WAITING.map((w, i) => ({ value: i, label: w.label }))}
            value={form.waiting}
            onChange={(waiting) => update({ waiting })}
          />
        )}
        {hasSize(form.vehicle) && (
          <fieldset className="sizes">
            <legend>Vehicle size, to avoid roads with lower limits</legend>
            {SIZES.map(({ key, label, max }) => (
              <div className="field" key={key}>
                <label htmlFor={`${id}-${key}`}>{label}</label>
                <input
                  id={`${id}-${key}`}
                  type="number"
                  inputMode="decimal"
                  min={0.1}
                  max={max}
                  step={0.1}
                  placeholder="Any"
                  value={form.size[key] ?? ''}
                  onChange={(e) => {
                    const value = Number(e.target.value)
                    update({ size: { ...form.size, [key]: value > 0 ? Math.min(max, value) : undefined } })
                  }}
                />
              </div>
            ))}
          </fieldset>
        )}
      </div>
    </div>
  )
}

export function FindRoutes() {
  const { form, search, go } = useJourney()
  const missing: PickTarget | null = !form.origin ? 'origin' : !form.destination ? 'destination' : null
  if (missing) {
    return (
      <button type="button" className="main-button find" onClick={() => go('search', missing)}>
        {missing === 'origin' ? 'Choose a starting point' : 'Choose a destination'}
      </button>
    )
  }
  return (
    <button type="button" className="main-button find" disabled={!isComplete(form)} onClick={search}>
      {isComplete(form) ? 'Find routes' : 'Set a date and time'}
    </button>
  )
}
