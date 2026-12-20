"""Joint departure-time and route optimisation (coarse to fine, branch and bound).

The traveller is ready at ``window.earliest`` and may leave up to
``window.latest``. Waiting is not free: a departure ``w`` seconds after the
earliest adds ``wait_weight * w`` seconds to the time term of J:

    J(t, P) = w_T * (T(P, t) + wait_weight * w)/T_ref + w_D * D(P)/D_ref + w_R * R(P, t)/R_ref

Running a full route search (let alone a Pareto search) at every candidate
departure is wasteful, so departures are explored coarse to fine:

1. Baseline. The fastest route leaving at the earliest time fixes the
   reference scales (shared by every departure, so J values compare) and the
   detour limit on drive time.
2. Coarse grid every ``coarse_step_s`` across the window. A departure is
   dropped when it cannot meet the arrival deadline, or when even the fastest
   conceivable drive would leave the forecast's coverage.
3. Screening by replay. A small library of verified routes (the baseline,
   then every route a search finds) is replayed at each grid departure. A
   replay costs one evaluation per edge, no search; its J is an upper bound
   on the best J at that departure.
4. Searches where they can matter. Each departure also has an admissible
   lower bound: wait plus the least possible drive time and distance, with
   exposure counted as zero (or at the evaluator's ``exposure_floor``). Departures are searched in order of their upper
   bound; one whose lower bound cannot beat the best J found so far is
   skipped (pruned), with no loss. Each search is the single-objective
   time-dependent search of ``search.time_dependent``.
5. Refinement. Around the best departure, steps are halved down to
   ``refine_step_s``: replay-screen both neighbours, search where the bound
   still allows an improvement.

Only the chosen departure gets the full alternatives treatment (see
``optimizer``). Guarantees are stated per result: the best departure is
optimal among the departures examined, up to the approximation of each
search (time buckets, truncation); departures between grid points finer
than ``refine_step_s`` are never examined, and a search budget can stop the
exploration early (reported). Nothing is recommended outside the forecast's
coverage or after the deadline.
"""

import math
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone

from .costs import DetourBounds, Objective, ObjectiveWeights, ReferenceScales, RouteMetrics, exposure_reference, objective
from .evaluation import RouteEvaluation, evaluate_route
from .schemas import EdgeId, PathResult
from .search.context import SearchContext
from .search.forecast_bound import ForecastBound, applies, least_known_drive
from .search.time_dependent import DEFAULT_TIME_RESOLUTION_S, search_route, tree_route

TOLERANCE = 1e-9  # relative slack when comparing J against a bound
MAX_GRID = 289    # departures in one coarse grid (24 h at 5 min)


FORECAST_TOLERANCE = 0.01  # per route search, only with a real forecast loaded (see ``search_route``)


@dataclass(frozen=True)
class DepartureWindow:
    earliest: datetime
    latest: datetime
    arrival_deadline: datetime | None = None

    def __post_init__(self):
        for t in (self.earliest, self.latest, self.arrival_deadline):
            if t is not None and t.utcoffset() is None:
                raise ValueError("departure window times must be timezone-aware")
        if self.latest < self.earliest:
            raise ValueError("latest departure is before earliest")
        if self.arrival_deadline is not None and self.arrival_deadline <= self.earliest:
            raise ValueError("arrival deadline must be after the earliest departure")

    @property
    def span_s(self) -> float:
        return (self.latest - self.earliest).total_seconds()


@dataclass(frozen=True)
class DepartureOptions:
    weights: ObjectiveWeights = ObjectiveWeights(time=1.0, exposure=1.0)
    detour: DetourBounds = DetourBounds(max_extra_ratio=0.25)  # on drive time, vs the baseline
    exposure_ref: float | None = None  # R_ref; default: the baseline's exposure
    wait_weight: float = 1.0           # a waiting second costs this many driving seconds
    coarse_step_s: float = 1800.0
    refine_step_s: float = 300.0
    max_searches: int = 8              # route searches after the baseline
    time_resolution_s: float = DEFAULT_TIME_RESOLUTION_S
    search_timeout_s: float = 20.0
    total_timeout_s: float = 60.0

    def __post_init__(self):
        if not (0 <= self.wait_weight < math.inf):
            raise ValueError("wait_weight must be finite and nonnegative")
        if not (0 < self.refine_step_s <= self.coarse_step_s < math.inf):
            raise ValueError("need 0 < refine_step_s <= coarse_step_s")
        if self.max_searches < 0:
            raise ValueError("max_searches must be nonnegative")
        if self.detour.max_extra_s is None and self.detour.max_extra_ratio is None:
            raise ValueError("a detour bound is required")


@dataclass(frozen=True)
class DepartureOption:
    """The best route known for one departure time."""

    departure: datetime          # UTC, when driving starts
    wait_s: float                # after the window's earliest departure
    path: PathResult | None
    evaluation: RouteEvaluation | None   # independent replay at this departure
    objective: Objective | None  # J including the priced wait
    status: str                  # searched | screened | pruned | outside_coverage | deadline | no_route
    approximate: bool = False    # from a bucketed or truncated search
    lower_bound: float | None = None  # admissible bound on J at this departure
    note: str = ""

    @property
    def value(self) -> float:
        return self.objective.value if self.objective and self.objective.rankable else math.inf

    @property
    def arrival(self) -> datetime | None:
        return self.evaluation.arrival if self.evaluation else None


@dataclass(frozen=True)
class DepartureStats:
    grid: int = 0                # coarse departures
    examined: int = 0            # distinct departures looked at (grid + refinement)
    searches: int = 0            # route searches, baseline included
    replays: int = 0             # library replays (screening)
    pruned: int = 0              # departures skipped because their bound could not win
    outside_coverage: int = 0
    deadline: int = 0
    library: int = 0             # distinct routes in the screening library
    truncated: bool = False      # search or time budget ran out before exploration finished
    seconds: float = 0.0


@dataclass(frozen=True)
class DepartureResult:
    status: str  # ok | no_route | no_forecast | outdated_forecast | no_feasible_departure | *_snap_failed
    best: DepartureOption | None
    leave_now: DepartureOption | None        # the best known route at the earliest departure
    options: tuple[DepartureOption, ...]     # every departure examined, in time order
    frontier: tuple[DepartureOption, ...]    # non-dominated on (arrival, exposure, distance)
    scales: ReferenceScales | None
    drive_limit_s: float | None
    stats: DepartureStats
    warnings: tuple[str, ...] = ()
    timings: dict = field(default_factory=dict)


def _coverage(exposure) -> tuple[datetime, datetime] | None:
    get = getattr(exposure, "coverage", None)
    return get() if callable(get) else None


def _grid(window: DepartureWindow, step: float) -> list[float]:
    span = window.span_s
    count = int(math.floor(span / step + 1e-9)) + 1
    if count > MAX_GRID:
        raise ValueError(f"departure grid of {count} points exceeds {MAX_GRID}; use a larger coarse step")
    points = [i * step for i in range(count)]
    if span - points[-1] > 1e-6:
        points.append(span)  # always consider the latest departure
    return points


def _frontier(options) -> tuple[DepartureOption, ...]:
    ranked = [o for o in options if o.evaluation is not None and o.evaluation.metrics.exposure is not None]

    def vec(o):
        m = o.evaluation.metrics
        return (m.wait_s + m.drive_s, m.exposure, m.length_m)

    keep = []
    for o in ranked:
        v = vec(o)
        if not any(all(a <= b + 1e-6 for a, b in zip(vec(p), v)) and vec(p) != v for p in ranked):
            if not any(vec(k) == v for k in keep):
                keep.append(o)
    return tuple(sorted(keep, key=lambda o: o.departure))


def optimise_departure(
    context: SearchContext,
    window: DepartureWindow,
    options: DepartureOptions = DepartureOptions(),
) -> DepartureResult:
    """Best departure in ``window`` and its route; ``context`` must depart at ``window.earliest``."""
    opts = options
    began = time.perf_counter()
    deadline_clock = began + opts.total_timeout_s
    earliest = window.earliest.astimezone(timezone.utc)
    if abs((context.start - earliest).total_seconds()) > 1e-6:
        raise ValueError("context must depart at the window's earliest time")
    warnings: set[str] = set()
    timings: dict = {}
    counters = dict(searches=0, replays=0, pruned=0, outside_coverage=0, deadline=0)
    truncated = False

    def budget(cap: float) -> float:
        if context.cancelled():
            return 0.0
        return max(0.0, min(cap, deadline_clock - time.perf_counter()))

    def finish(status, best=None, leave_now=None, found=(), scales=None, limit=None, grid=0, library=0):
        found = tuple(sorted(found, key=lambda o: o.departure))
        stats = DepartureStats(grid=grid, examined=len(found), library=library, truncated=truncated,
                               seconds=round(time.perf_counter() - began, 3), **counters)
        timings["total_s"] = stats.seconds
        frontier = _frontier(found)
        return DepartureResult(status, best, leave_now, found, frontier, scales, limit, stats,
                               tuple(sorted(warnings)), timings)

    # 1. Baseline: fastest drive leaving at the earliest time.
    time_only, unit = ObjectiveWeights(time=1.0), ReferenceScales(1.0, 1.0, 1.0)
    fastest = search_route(context, time_only, unit, time_resolution_s=opts.time_resolution_s,
                           timeout_s=budget(opts.search_timeout_s))
    counters["searches"] += 1
    timings["baseline_s"] = round(fastest.stats.seconds, 3)
    if fastest.path.status != "ok":
        truncated = fastest.stats.truncated
        return finish(fastest.path.status)
    base_eval = evaluate_route(context.graph, fastest.path, context.start, context.travel_time,
                               context.exposure, policy=context.policy)
    base = base_eval.metrics
    exposure_ref, problem = exposure_reference(base, opts.exposure_ref or None, context.exposure)
    if problem:
        warnings.add("baseline exposure is zero or unknown; exposure scale set to 1")
    scales = ReferenceScales.from_baseline(base, exposure_ref)
    drive_limit = max(opts.detour.limit_s(base), 1.0)
    lb_s, lb_m = context.drive_lower_bounds()
    w = opts.weights
    least_exposure = context.exposure_floor * lb_s

    def lower_bound(wait: float) -> float:
        return (w.time * (lb_s + opts.wait_weight * wait) / scales.time_s
                + w.distance * lb_m / scales.distance_m
                + w.exposure * least_exposure / scales.exposure)

    def waited(wait: float) -> float:
        return w.time * opts.wait_weight * wait / scales.time_s

    def forecast_bound(wait: float) -> float:
        """A tighter bound from the loaded forecast, worth one Dijkstra to skip a search."""
        ctx = context_at(wait)
        origins = [s for tier in ctx.origin_tiers for s in tier]
        destinations = [s for tier in ctx.destination_tiers for s in tier]
        if (not applies(ctx) or not w.exposure
                or {s.edge_id for s in origins} & {s.edge_id for s in destinations}):  # a trip along one road
            return -math.inf
        if not ctx.timed_closures:
            # A feasible route settles which snapped roads the search will use. It
            # reuses the bound between those, and the route may win at other departures.
            found = tree_route(ctx, w, scales, max_duration_s=drive_cap(wait))
            if found.path.status == "ok":
                if consider(wait, found.path, "screened", False) is not None:
                    add_to_library(found.path)
                if found.stats.gap is not None:
                    return waited(wait) + found.cost / (1.0 + found.stats.gap)
        bound = ForecastBound(ctx, origins, destinations, w.time / scales.time_s, w.distance / scales.distance_m,
                              w.exposure / scales.exposure, {}, drive_cap(wait))
        return waited(wait) + bound.route_bound()

    coverage = _coverage(context.exposure)
    contexts: dict[float, SearchContext] = {0.0: context}

    def context_at(wait: float) -> SearchContext:
        if wait not in contexts:
            contexts[wait] = context.for_departure(earliest + timedelta(seconds=wait))
        return contexts[wait]

    def drive_cap(wait: float) -> float:
        cap = drive_limit
        if window.arrival_deadline is not None:
            cap = min(cap, (window.arrival_deadline - earliest).total_seconds() - wait)
        return cap

    def admissible(wait: float) -> str | None:
        """Why this departure cannot be recommended, or None."""
        depart = earliest + timedelta(seconds=wait)
        if lb_s > drive_cap(wait):
            return "deadline"
        if coverage is not None and (depart < coverage[0] or depart + timedelta(seconds=lb_s) > coverage[1]):
            return "outside_coverage"
        return None

    # Without a forecast for any way through, no departure can be compared with another.
    if w.exposure and least_known_drive(context) > drive_limit:
        warnings.add("no forecast for any route within the limits; departure times cannot be compared")
        return finish("no_forecast", scales=scales, limit=drive_limit)

    def score(evaluation: RouteEvaluation, wait: float) -> Objective:
        metrics = replace(evaluation.metrics, wait_s=wait)
        return objective(metrics, w, scales, wait_weight=opts.wait_weight)

    library: list[PathResult] = []
    seen_paths: set[tuple[EdgeId, ...]] = set()
    known: dict[float, DepartureOption] = {}  # wait -> best option so far
    searched: set[float] = set()

    def consider(wait: float, path: PathResult, status: str, approximate: bool) -> DepartureOption | None:
        ctx = context_at(wait)
        evaluation = evaluate_route(ctx.graph, path, ctx.start, ctx.travel_time, ctx.exposure, policy=ctx.policy)
        if evaluation.problems or evaluation.metrics.drive_s > drive_cap(wait) + 1e-6:
            return None
        if coverage is not None and evaluation.arrival > coverage[1]:
            return None
        evaluation = replace(evaluation, metrics=replace(evaluation.metrics, wait_s=wait))
        option = DepartureOption(ctx.start, wait, path, evaluation, score(evaluation, wait), status, approximate,
                                 lower_bound(wait))
        current = known.get(wait)
        if current is None or option.value < current.value - TOLERANCE or (
                current.status != "searched" and status == "searched" and option.value <= current.value):
            known[wait] = option
        return option

    def add_to_library(path: PathResult) -> None:
        if path.edges not in seen_paths:
            seen_paths.add(path.edges)
            library.append(path)
            # Screen every admissible departure with the new route (a bucketed
            # search elsewhere can miss what a replay finds).
            for wait in list(known):
                if known[wait].status not in ("outside_coverage", "deadline"):
                    screen(wait, [path])

    def screen(wait: float, paths) -> None:
        for path in paths:
            counters["replays"] += 1
            consider(wait, path, "screened", False)

    def examine(wait: float) -> bool:
        """Register a departure and screen it with the library. False if inadmissible."""
        if wait in known:
            return known[wait].status not in ("outside_coverage", "deadline")
        reason = admissible(wait)
        depart = earliest + timedelta(seconds=wait)
        if reason is not None:
            counters[reason] += 1
            known[wait] = DepartureOption(depart, wait, None, None, None, reason, lower_bound=lower_bound(wait))
            return False
        known[wait] = DepartureOption(depart, wait, None, None, None, "screened", lower_bound=lower_bound(wait))
        screen(wait, library)
        return True

    def incumbent() -> float:
        return min((o.value for o in known.values()), default=math.inf)

    def search_at(wait: float) -> None:
        nonlocal truncated
        ctx = context_at(wait)
        result = search_route(ctx, w, scales, time_resolution_s=opts.time_resolution_s,
                              max_duration_s=drive_cap(wait), timeout_s=budget(opts.search_timeout_s),
                              tolerance=FORECAST_TOLERANCE, cost_cap=incumbent() - waited(wait))
        counters["searches"] += 1
        searched.add(wait)
        timings[f"search_{int(wait)}s"] = round(result.stats.seconds, 3)
        if result.stats.truncated:
            truncated = True
        if result.path.status == "ok":
            approximate = not result.stats.exact
            if approximate:
                warnings.add("approximate: some departures were searched with time buckets or truncated")
            option = consider(wait, result.path, "searched", approximate)
            if option is not None:
                add_to_library(result.path)
            elif known[wait].status == "screened" and known[wait].path is None:
                known[wait] = replace(known[wait], status="no_route", note="search found no verifiable route")
        else:
            current = known[wait]
            if current.path is None:
                known[wait] = replace(current, status="no_route", note=result.path.status)
            else:
                known[wait] = replace(current, note=f"search: {result.path.status}")

    def search_budget_left() -> bool:
        nonlocal truncated
        if counters["searches"] - 1 >= opts.max_searches or budget(math.inf) <= 0:
            truncated = True
            return False
        return True

    def branch_and_bound(waits) -> None:
        """Search the given departures, best upper bound first, pruning by lower bound."""
        pending = [x for x in waits if x not in searched and known[x].status not in ("outside_coverage", "deadline")]
        while pending:
            pending.sort(key=lambda x: (known[x].value, x))
            wait = pending.pop(0)
            if lower_bound(wait) >= incumbent() - TOLERANCE * max(1.0, abs(incumbent())):
                counters["pruned"] += 1
                if known[wait].path is None:
                    known[wait] = replace(known[wait], status="pruned")
                continue
            if not search_budget_left():
                return
            # Within the tolerance of the searches themselves: what is skipped
            # could improve on the best departure by no more than they might miss.
            if math.isfinite(incumbent()) and (1.0 + FORECAST_TOLERANCE) * forecast_bound(wait) >= incumbent():
                counters["pruned"] += 1
                searched.add(wait)
                if known[wait].path is None:
                    known[wait] = replace(known[wait], status="pruned")
                continue
            search_at(wait)
            # A bound takes tens of megabytes; only the best departure needs its own again.
            best_wait = min(known, key=lambda x: (known[x].value, x))
            for x, ctx in contexts.items():
                if x != best_wait:
                    ctx.forecast_windows.clear()

    # 2-3. Coarse grid, screened by replaying the library (seeded with the baseline).
    library.append(fastest.path)
    seen_paths.add(fastest.path.edges)
    started = time.perf_counter()
    grid = _grid(window, opts.coarse_step_s)
    admissible_waits = [x for x in grid if examine(x)]
    timings["screen_s"] = round(time.perf_counter() - started, 3)
    if not admissible_waits:
        reasons = sorted({o.status for o in known.values()})
        if known[0.0].status == "outside_coverage":
            warnings.add("the forecast ends before any departure could arrive; departure times cannot be compared")
            return finish("no_forecast", found=known.values(), scales=scales, limit=drive_limit, grid=len(grid),
                          library=len(library))
        warnings.add(f"no departure in the window is admissible ({', '.join(reasons)})")
        return finish("no_feasible_departure", found=known.values(), scales=scales, limit=drive_limit,
                      grid=len(grid), library=len(library))

    time_invariant = (context.travel_time_invariant and getattr(context.exposure, "time_invariant", False)
                      and not context.timed_closures)
    if time_invariant and opts.wait_weight * w.time > 0:
        # Every departure has the same routes and costs; waiting only adds cost.
        branch_and_bound([admissible_waits[0]])
        warnings.add("nothing depends on the departure time; the earliest admissible departure is best")
    else:
        # 4. Coarse searches.
        branch_and_bound(admissible_waits)
        # 5. Refine around the best departure.
        step = opts.coarse_step_s / 2
        while step >= opts.refine_step_s - 1e-9 and not truncated:
            best_wait = min(known, key=lambda x: (known[x].value, x))
            if math.isinf(known[best_wait].value):
                break
            near = [round(best_wait + d, 6) for d in (-step, step) if 0 <= best_wait + d <= window.span_s]
            near = [x for x in near if examine(x)]
            branch_and_bound(near)
            step /= 2
    timings["explore_s"] = round(time.perf_counter() - started, 3)

    ranked = [o for o in known.values() if o.path is not None and o.objective and o.objective.rankable]
    if not ranked:
        # The baseline can be driven; only its fog, like that of every other route found, is unknown.
        status = "no_forecast" if known[0.0].path is not None else "no_route"
        warnings.add("no verifiable route with a known exposure at any admissible departure")
        return finish(status, found=known.values(), scales=scales, limit=drive_limit, grid=len(grid),
                      library=len(library))
    best = min(ranked, key=lambda o: (o.value, o.wait_s))
    leave_now = known.get(0.0) if known.get(0.0) and known[0.0].path is not None else None

    if truncated:
        warnings.add("departure exploration stopped by its search or time budget; a better departure may exist")
    warnings.add(f"departures examined on a grid (coarse {opts.coarse_step_s / 60:g} min, finest"
                 f" {opts.refine_step_s / 60:g} min); times between them are not examined")
    if best.status != "searched":
        warnings.add("best departure's route comes from replaying a route found at another departure")
    warnings.update(w_ for w_ in fastest.path.warnings if not w_.startswith("approximate"))
    return finish("ok", best, leave_now, known.values(), scales, drive_limit, len(grid), len(library))
