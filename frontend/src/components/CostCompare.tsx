import type { ApiRoute, OptimizeResponse } from '../api/types'
import type { JourneyView } from '../lib/journey'
import { minutes, weightText, whyText, worst } from '../lib/scoring'
import { distance, duration } from '../lib/time'
import { useJourney } from '../state/journeyContext'
import './profile.css'

// How the server scored each route, term by term, in minutes of driving.
// cost = travel time + fog weight x fog-risk time, where each second driven
// counts as 0 s of fog risk in visibility of 1 km or more, 0.25 s at 500 m,
// 1 s at 200 m and 3 s at 50 m or less (backend pathfinding/visibility.py).

export function CostCompare() {
  const { view, response } = useJourney()
  if (!view || !response?.objective?.fog_risk_on_time_scale) return null
  const routes = view.routes.filter((r) => r.api.cost_breakdown)
  if (routes.length === 0) return null
  const best = routes.find((r) => r.id === view.recommendedId) ?? null
  const weight = response.objective.fog_weight
  const rows: [string, (r: ApiRoute) => string][] = [
    ['Travel time', (r) => duration(r.drive_s)],
    ['Distance', (r) => distance(r.length_m)],
    ['Fog risk', (r) => minutes(r.exposure.value)],
    ['Under 1 km visibility', (r) => minutes(r.fog_summary?.low_visibility_s)],
    ['Under 200 m (dense)', (r) => minutes(r.fog_summary?.dense_fog_s)],
    ['Worst visibility', worst],
    [`Fog cost (${weightText(weight ?? 0)})`, (r) => minutes(r.cost_breakdown?.fog_s)],
    ['Total cost', (r) => minutes(r.cost_breakdown?.total_s)],
  ]
  const others = best ? routes.filter((r) => r.id !== best.id) : []
  return (
    <section className="block cost-compare">
      <h2>How the routes are scored</h2>
      <p className="quiet">
        Cost = travel time + {weightText(weight ?? 0)} fog-risk time. Each minute driven counts as no fog risk in visibility of 1 km or more, 15 s at 500 m, 1 min at
        200 m and 3 min at 50 m or less. The lowest total is recommended.
      </p>
      <div className="cost-table-wrap">
        <table className="cost-table">
          <thead>
            <tr>
              <th scope="col">
                <span className="sr-only">Measure</span>
              </th>
              {routes.map((r) => (
                <th key={r.id} scope="col" data-best={r.id === view.recommendedId}>
                  {r.title}
                  <small>{r.name}</small>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map(([name, value]) => (
              <tr key={name} data-total={name === 'Total cost'}>
                <th scope="row">{name}</th>
                {routes.map((r) => (
                  <td key={r.id} data-best={r.id === view.recommendedId}>
                    {value(r.api)}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {best && others.length > 0 && (
        <ul className="reasons">
          {others.map((r) => {
            const text = whyText(r, best, weight)
            return text && <li key={r.id}>{text}</li>
          })}
        </ul>
      )}
      <Sensitivity response={response} view={view} />
    </section>
  )
}

/** Which route wins as fog counts for more: exact for these routes, as cost is linear in the weight. */
function Sensitivity({ response, view }: { response: OptimizeResponse; view: JourneyView }) {
  const rows = response.weight_sensitivity
  if (!rows || rows.length === 0) return null
  const titleOf = (id: string) => {
    const r = view.routes.find((x) => x.id === id)
    return r ? r.name : id
  }
  const asked = response.objective?.fog_weight ?? null
  return (
    <div className="sensitivity">
      <h3>If fog counted for more or less</h3>
      <ol>
        {rows.map((row) => (
          <li key={row.fog_weight} data-asked={asked !== null && Math.abs(row.fog_weight - asked) < 1e-6} data-winner-best={row.winner === view.recommendedId}>
            <b>{weightText(row.fog_weight)}</b>
            <span>{titleOf(row.winner)}</span>
          </li>
        ))}
      </ol>
      <p className="quiet">
        {new Set(rows.map((r) => r.winner)).size === 1
          ? 'The same route wins at every weight: fog does not change this choice.'
          : 'Fog weight ×0 is time alone. The weight you chose is marked.'}
      </p>
    </div>
  )
}
