# FogRoute routing algorithm research and design

## Scope

FogRoute has a directed road graph and an estimated traversal function
`T(e, departure_time)`. Visibility changes by location and forecast time, so a
route must be evaluated using the arrival time at each edge rather than using
one weather snapshot for the whole trip.

This document records the algorithm decision before treating the current
implementation as a production live-navigation algorithm.

## Findings

The FIFO property means that an earlier departure on the same edge cannot
arrive later than a later departure. FIFO time-dependent shortest paths are
tractable and support label-setting methods; see Dean's treatment of the
problem and the KIT survey:

- Brian Dean, *Shortest Paths in FIFO Time-Dependent Networks: Theory and
  Algorithms*: https://people.csail.mit.edu/bdean/tdsp.pdf
- Geisberger and Sanders, *Time-Dependent Route Planning*:
  https://i11www.iti.kit.edu/extra/publications/dw-tdrp-09.pdf

Raw forecast-derived speed functions are not automatically FIFO. For example,
a later departure may reach an edge after fog clears and arrive before an
earlier departure. Without waiting, non-FIFO time-dependent shortest path is
computationally difficult: Zeitz proves NP-hardness for several non-FIFO
representations:

- https://doi.org/10.1016/j.ipl.2022.106287

Allowing waiting or discretising time changes the problem and its cost. A
time-expanded network makes that cost explicit, but its size grows with the
number of time buckets and graph edges. It is therefore useful for small exact
validation fixtures, not as the default Northern India road graph.

D* Lite is designed to reuse search work after local graph-cost changes. It is
appropriate for repeated replanning from a moving vehicle, but it does not
make a non-FIFO temporal cost model correct by itself:

- Koenig and Likhachev, *D* Lite*, AAAI 2002:
  https://idm-lab.org/bib/abstracts/Koen02e.html

## Comparison

| Algorithm | Time-dependent costs | Non-FIFO | Live updates | Computational cost | FogRoute suitability |
|---|---|---|---|---|---|
| Time-dependent A* | Yes, when edge arrival functions satisfy FIFO and the heuristic is a lower bound | No, not without label correction or time expansion | Re-run; incremental reuse is separate | Lower search work than Dijkstra with a valid heuristic | Primary planner after a FIFO envelope is applied |
| Time-dependent Dijkstra | Yes under the same FIFO assumptions | No in its label-setting form | Reliable baseline and small-graph oracle | More expansions than A* | Validation and fallback, not default at regional scale |
| Label-correcting non-FIFO search | Yes | Yes, with explicit assumptions and bounded time representation | Possible, but labels can multiply | Potentially very high; unrestricted continuous non-FIFO routing is hard | Research/offline comparison only |
| Time-expanded network | Yes after discretisation | Yes, if waiting and transitions are represented | Rebuild/update affected time layers | Memory grows with time resolution | Small fixtures and safety-policy experiments |
| D* Lite/LPA* | Usually static or discrete edge-cost updates | Not inherently | Excellent for repeated local replanning | Amortised benefit when updates are local | Replanning layer, not the primary temporal solver |
| Multi-objective label/Pareto search | Yes with a suitable temporal oracle | Depends on temporal oracle | Possible but expensive | Number of nondominated labels can grow quickly | Later alternative generation; not first production path |

## Recommendation

### Initial route search

Use the existing time-dependent A* as the primary algorithm, but make its
contract explicit: edge arrival functions must be FIFO and all costs must be
non-negative. Apply a FIFO closure/envelope to forecast-derived edge arrival
samples before using them in the planner. The envelope is conservative: it
replaces a decreasing sampled arrival function with the running maximum over
earlier departures. This preserves arrival-time consistency at the cost of
possibly overstating an advantageous later departure.

Use time-dependent Dijkstra on small fixtures as the correctness baseline.
The A* heuristic must be based on a lower bound that ignores fog penalties
(for example, straight-line distance divided by the global maximum allowed
speed). It must not use an optimistic but unverified weather penalty.

### FIFO guarantee and domain

`FifoEnvelopeTravelTime` fixes one reference epoch and a finite supported
domain. It samples the raw arrival function, replaces the ordinates with their
prefix maximum, and linearly interpolates them. A prefix maximum is
nondecreasing; linear interpolation of a nondecreasing sequence is
nondecreasing. Therefore the represented piecewise-linear surrogate is FIFO
at every time inside that domain, assuming finite raw sample results. This is
not a proof about the continuous forecast between grid points or about the
physical road. Calls outside the fixed horizon are rejected. Partial-edge
fractions use separate envelopes with the same finite-domain guarantee. The
API's coarse regional default is a documented performance/accuracy trade-off;
the route is optimal only for that discretized surrogate.

### Active-route updates

Use receding-horizon replanning from the user's current snapped position. A
weather refresh should trigger a new search only when the route's remaining
cost changes materially, a severe segment appears/disappears, or the refresh
interval expires. A practical initial policy is 5–15 minutes with hysteresis
and a minimum improvement threshold, subject to operational measurement.

D* Lite/LPA* can be added after the edge-cost update pattern is measured. It
can reuse work for local changes, but the first implementation should prefer a
fresh FIFO A* search because it is simpler to validate and avoids implying that
incremental search solves the temporal model.

### Multi-objective policy

Keep travel time, fog exposure, minimum visibility, uncertainty and distance as
separate output metrics. For route selection, use a configurable weighted
objective only after applying hard safety constraints (for example, reject or
strongly constrain an edge below a configured visibility threshold). Generate
alternatives by varying the policy and retain the metrics needed for user
comparison. Do not call the resulting fog score a calibrated probability.

## Satellite-ground fusion boundary

The MOSDAC INSAT product documentation identifies L2B/L2C FOG products and
the imager channels. The INSAT-3D/3DR product-format document describes HDF5
datasets, scale/offset/fill metadata and geolocation arrays:

- Products: https://www.mosdac.gov.in/insat-3dr-data-products
- Product format: https://www.mosdac.gov.in/look/DOCS/INSAT3D_Products.pdf
- INSAT-3DR introduction: https://www.mosdac.gov.in/insat-3dr-introduction

The adapter therefore accepts an explicit FOG-code mapping supplied from the
product documentation, preserves raw flags and quality metadata, and never
infers fog from an arbitrary thermal-channel difference. The current repository
contains a clearly labelled JSON fixture for integration tests; no live MOSDAC
file has been downloaded or processed in this environment. Accordingly,
satellite-assisted routing is fixture-tested, not live-satellite validated.

For live fusion, each source is evidence with freshness, quality and spatial
resolution. Agreement increases confidence; disagreement is retained in the
provenance and lowers confidence rather than silently selecting one source.
An unavailable or stale satellite sample leaves the weather path operational
but marks reduced confidence. Ground observations, when available, should
remain the primary visibility evidence near a station; forecast and satellite
evidence fill spatial gaps without being labelled as observations.

## Known validation boundary

The current sampled speed model correctly evaluates multiple spatial samples
and evaluates each interval at the estimated traversal time. It explicitly
reports unknown visibility samples. The repository also includes a sampled FIFO
checker, which is a diagnostic rather than a proof. A production deployment
must use the FIFO envelope described above before claiming FIFO correctness.
