import { useEffect, useState } from 'react'
import type { ScenarioSummary } from '../api/types'
import { bandOf, LEVEL_LABEL, metresText } from '../lib/visibility'
import { PRIORITIES, useJourney } from '../state/journeyContext'
import { Icon } from './Icon'
import './demo.css'

// Demo mode: the real router on a real road network, with fog the server
// simulates for a named scenario instead of a forecast. Everything about it
// says "simulated"; nothing in it is a prediction.

/** Visibilities to try in a scenario's fog, from very dense to clear. */
const VISIBILITIES = [40, 80, 150, 300, 600, 900, 2000]

function useScenarios(): ScenarioSummary[] | null {
  const { scenarios } = useJourney()
  const [list, setList] = useState<ScenarioSummary[] | null>(null)
  useEffect(() => {
    if (!scenarios) return
    const abort = new AbortController()
    scenarios(abort.signal).then(
      (answer) => !abort.signal.aborted && setList(answer.available ? answer.scenarios : []),
      () => !abort.signal.aborted && setList([]),
    )
    return () => abort.abort()
  }, [scenarios])
  return list
}

/** The scenarios on the home screen. */
export function DemoScenarios() {
  const list = useScenarios()
  const { startDemo } = useJourney()
  if (!list || list.length === 0) return null
  return (
    <div className="quick demo-list">
      <h2>
        Fog demo <span className="demo-badge">Simulated fog</span>
      </h2>
      <p className="quiet">The real router on real roads, through fog made up for each case. Not a forecast.</p>
      <ul>
        {list.map((s) => (
          <li key={s.id}>
            <button type="button" onClick={() => startDemo(s)}>
              <b className="demo-letter">{s.id}</b>
              <span>
                {s.title}
                <small>
                  {s.origin} to {s.destination}
                </small>
              </span>
              <Icon name="right" />
            </button>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** On the results: what the scenario is, what should happen, and the dials that change it. */
export function DemoPanel() {
  const { trip, response, replan, go, update } = useJourney()
  const list = useScenarios()
  const demo = trip.demo
  const info = response?.scenario
  if (!demo || !info) return null
  const summary = list?.find((s) => s.id === demo.scenario)
  const visibility = demo.visibilityM ?? summary?.default_visibility_m ?? null
  return (
    <section className="block demo-panel" aria-label="Fog demo">
      <p className="demo-banner">
        <Icon name="alert" /> SIMULATED FOG · scenario {info.id}: not a forecast
      </p>
      <h2>{info.title}</h2>
      <p>{info.question}</p>
      <p className="quiet">
        <b>Expected:</b> {info.expectation}
      </p>
      {info.snapshot && (
        <p className="demo-note">
          <b>Frozen at departure.</b> Every road is priced with the fog as it is when you leave, as a router reading only current conditions would. The fog that forms
          later is not seen, so the route chosen here is the one that drives into it. Untick the box to price each road at the time you reach it.
        </p>
      )}
      <div className="demo-controls">
        <fieldset>
          <legend>Visibility in the fog ({info.adjustable})</legend>
          <div className="demo-chips">
            {VISIBILITIES.map((m) => {
              const level = bandOf(m)
              return (
                <button
                  key={m}
                  type="button"
                  aria-pressed={visibility === m}
                  data-level={level}
                  title={LEVEL_LABEL[level]}
                  onClick={() => replan({ demo: { ...demo, visibilityM: m } })}
                >
                  <i />
                  {metresText(m)}
                </button>
              )
            })}
          </div>
        </fieldset>
        <fieldset>
          <legend>How much fog counts</legend>
          <div className="demo-chips">
            {PRIORITIES.map((p, i) => (
              <button key={p.short} type="button" aria-pressed={trip.priority === i} onClick={() => replan({ priority: i })}>
                {p.short} <small>×{p.fog}</small>
              </button>
            ))}
          </div>
        </fieldset>
        {(summary?.snapshot_comparison ?? info.id === 'C') && (
          <label className="demo-toggle">
            <input type="checkbox" checked={demo.snapshot} onChange={(e) => replan({ demo: { ...demo, snapshot: e.target.checked } })} />
            <span>
              Freeze the fog as it is at departure
              <small>What a router reading only current conditions would see</small>
            </span>
          </label>
        )}
      </div>
      <button
        type="button"
        className="second-button"
        onClick={() => {
          update({ demo: null })
          go('home')
        }}
      >
        Leave the demo
      </button>
    </section>
  )
}
