"""Route alternatives: fastest, shortest, lowest-exposure and balanced candidates.

All searches share one ``SearchContext`` (graph, feasibility cache, lower
bounds, exposure cache). The steps:

1. Fastest route, minimising drive time only. It is the baseline: it sets the
   reference scales of J and the detour limit, and it is always returned.
2. Within the detour limit: balanced (the caller's weights), lowest
   exposure (exposure, time as tie-break) and shortest (distance, time as
   tie-break). When the balanced route has exactly zero exposure and the
   weights make that provably sufficient (see ``_balanced_is_lowest``), it
   is also the lowest-exposure route and that search is skipped.
   Optional Pareto search (``pareto_routes``) adds its frontier as candidates.
3. Every candidate is replayed independently with ``evaluate_route``: it must
   be feasible at its entry times and within the detour limit, or it is
   rejected. Its reported metrics come from the replay, not from the search.
4. Candidates driving the same roads are merged (roles combined). One that
   overlaps an accepted route by more than ``max_overlap`` of the shorter
   route's length, or is dominated on (time, distance, exposure) by one, is
   rejected with the reason recorded. The lowest-exposure route is exempt from
   the overlap filter, and so is a balanced route that scores over 1% better
   than the one it overlaps. A dominated lowest-exposure route passes its
   role to the dominating one.
5. Extras on different roads (``search.plateaus``): locally best roads between
   the two ends, replayed like the rest. They must fit the detour limit and
   overlap no accepted route by more than ``max_overlap``; among those, cheap
   ones on roads not used yet come first. They are *not* held to dominance: a
   second highway is usually slower, longer and a little foggier than the
   first, and it is still the choice somebody wants when the first is closed,
   tolled or disliked. Its cost is reported next to it.
6. ``Choices`` says how many were wanted and found and, when there are fewer,
   why: the detour limit (and by how much), only near-identical roads, no
   other road at all, or no time left.

This is a candidate generator. Weighted searches find supported points of the
trade-off only, and the default 60 s time buckets are approximate; neither
guarantees every Pareto-optimal route. Results say so. Exposure comes from
whatever evaluator the context holds; with the mocks it means nothing about
real fog, and it is never a probability.
"""

import time
from dataclasses import dataclass, field, replace

from .costs import DetourBounds, Objective, ObjectiveWeights, ReferenceScales, RouteMetrics, objective
from .evaluation import RouteEvaluation, evaluate_route
from .schemas import EdgeId, PathResult
from .search.context import SearchContext
from .search.multiobjective import pareto_routes
from .search.forecast_bound import applies
from .search.plateaus import plateaus_between
from .search.time_dependent import DEFAULT_TIME_RESOLUTION_S, search_route

# Limits that only act when a real forecast is loaded (see ``search_route``).
# Light haze nearly everywhere makes thousands of routes almost equal; without
# these a 250 km trip spends minutes ranking differences of a percent or two.
FORECAST_TOLERANCE = {"balanced": 0.01, "lowest_exposure": 0.05}
FORECAST_MAX_LABELS = 600_000
MAX_REPLAYS = 48       # proposals for different roads looked at
BANNED_TURN_ROUNDS = 2  # times the trees are grown again without roads entered by a forbidden turn
OVERLAP_COST = 0.5     # sharing every road with a known route costs as much as a score this share worse
LOOK_BEYOND = 1.75     # times the fastest drive, or
LOOK_BEYOND_S = 7200.0 # this much longer: where to look for roads the detour limit leaves out
SIMILAR_SCORE = 0.01  # a balanced route this much better than one it overlaps is kept
TIE_BREAK = 1e-3  # weight of time in the shortest and lowest-exposure searches
ROLE_ORDER = ("fastest", "lowest_exposure", "balanced", "shortest", "alternative", "pareto")


@dataclass(frozen=True)
class Preferences:
    weights: ObjectiveWeights = ObjectiveWeights(time=1.0, exposure=1.0)  # balanced
    detour: DetourBounds = DetourBounds(max_extra_ratio=0.25)
    exposure_ref: float | None = None   # R_ref; default: the fastest route's exposure
    time_resolution_s: float = DEFAULT_TIME_RESOLUTION_S
    max_overlap: float = 0.8            # share of the shorter route's length
    extra_alternatives: int = 2
    max_routes: int | None = None       # of everything together; default: no limit
    pareto: bool = False
    pareto_resolution_s: float = DEFAULT_TIME_RESOLUTION_S
    search_timeout_s: float = 60.0
    total_timeout_s: float = 180.0

    def __post_init__(self):
        if not 0 < self.max_overlap <= 1:
            raise ValueError("max_overlap must be in (0, 1]")
        if self.extra_alternatives < 0 or (self.max_routes is not None and self.max_routes < 1):
            raise ValueError("extra_alternatives must be nonnegative and max_routes positive")
        if self.detour.max_extra_s is None and self.detour.max_extra_ratio is None:
            raise ValueError("a detour bound is required (it bounds the time-dependent search)")


@dataclass(frozen=True)
class Candidate:
    roles: tuple[str, ...]
    path: PathResult
    evaluation: RouteEvaluation          # independent replay
    objective: Objective                 # J under the balanced weights
    approximate: bool                    # search was bucketed or truncated
    search_s: float
    extra_s: float = 0.0                 # versus the fastest route
    extra_m: float = 0.0
    exposure_change: float | None = None
    explanation: str = ""
    gap: float | None = None             # proven: the best route for J costs at most this share less

    @property
    def metrics(self) -> RouteMetrics:
        return self.evaluation.metrics

    @property
    def vector(self) -> tuple[float, float, float | None]:
        m = self.metrics
        return (m.drive_s, m.length_m, m.exposure)


@dataclass(frozen=True)
class Rejection:
    role: str
    reason: str
    metrics: RouteMetrics | None = None


@dataclass(frozen=True)
class Choices:
    """How many really different routes there are, and why not more."""
    wanted: int
    found: int
    reason: str | None = None            # detour_limit | similar_only | no_other_road | time | None: enough
    next_extra_s: float | None = None    # detour_limit: extra driving the next different road needs


@dataclass(frozen=True)
class AlternativesResult:
    status: str                          # ok | no_route | origin_snap_failed | ...
    candidates: tuple[Candidate, ...]    # fastest first
    rejected: tuple[Rejection, ...]
    scales: ReferenceScales | None
    horizon_s: float | None
    timings: dict = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    choices: Choices | None = None


def overlap(a: RouteEvaluation, b: RouteEvaluation) -> float:
    """Length driven on the same directed roads, as a share of the shorter route."""
    mine: dict[EdgeId, float] = {}
    for t in a.traversals:
        mine[t.edge_id] = mine.get(t.edge_id, 0.0) + t.length_m
    theirs: dict[EdgeId, float] = {}
    for t in b.traversals:
        theirs[t.edge_id] = theirs.get(t.edge_id, 0.0) + t.length_m
    shared = sum(min(length, theirs[e]) for e, length in mine.items() if e in theirs)
    shorter = min(a.metrics.length_m, b.metrics.length_m)
    return 1.0 if shorter <= 0 else min(1.0, shared / shorter)


def _dominates(a: Candidate, b: Candidate) -> bool:
    return _beats(a.metrics, b.metrics)


def _beats(a: RouteMetrics, b: RouteMetrics, tolerance: float = 1e-6) -> bool:
    va, vb = (a.drive_s, a.length_m, a.exposure), (b.drive_s, b.length_m, b.exposure)
    if va[2] is None or vb[2] is None:
        return False  # unknown exposure cannot be compared
    return (all(x <= y + tolerance for x, y in zip(va, vb))
            and any(x < y - tolerance for x, y in zip(va, vb)))


def _explain(c: Candidate, units: str) -> str:
    if "fastest" in c.roles:
        base = "fastest feasible route (baseline)"
    else:
        base = f"+{c.extra_s / 60:.1f} min, {c.extra_m / 1000:+.1f} km vs fastest"
    m = c.metrics
    if m.exposure is None:
        exposure = f"exposure unknown ({m.exposure_status})"
    elif c.exposure_change is None or "fastest" in c.roles:
        exposure = f"exposure {m.exposure:.0f} {units}"
    else:
        exposure = f"exposure {m.exposure:.0f} {units} ({c.exposure_change:+.0f})"
    note = "; approximate search" if c.approximate else ""
    return f"{' + '.join(c.roles)}: {base}; {exposure}{note}"


def _balanced_is_lowest(result, weights: ObjectiveWeights, replay) -> bool:
    if result is None or result.path.status != "ok" or result.stats.truncated:
        return False
    if weights.distance != 0 or weights.exposure * TIE_BREAK > weights.time:
        return False
    return replay(result.path).metrics.exposure == 0


def _distinct(routes: list[Candidate], max_overlap: float) -> list[Candidate]:
    """``routes`` without those that mostly repeat an earlier one."""
    out: list[Candidate] = []
    for c in routes:
        if all(overlap(c.evaluation, k.evaluation) <= max_overlap for k in out):
            out.append(c)
    return out


def _most_useful(kept: list[Candidate], limit: int, max_overlap: float) -> tuple[list[Candidate], list[Candidate]]:
    """The best-scoring route, the fastest, then different roads before near repeats; in the given order."""
    best = min(kept, key=lambda c: c.objective.value if c.objective.rankable else float("inf"))
    first = [best, *(c for c in kept if "fastest" in c.roles and c is not best)]
    rest = [c for c in kept if c not in first]
    different = [c for c in _distinct(first + rest, max_overlap) if c not in first]
    chosen = (first + different + [c for c in rest if c not in different])[:limit]
    return [c for c in kept if c in chosen], [c for c in kept if c not in chosen]


def _forbidden_turns(context: SearchContext, path: PathResult) -> set[EdgeId]:
    edges = [context.graph.edges[e] for e in path.edges]
    static = context.view.static
    return {b.id for a, b in zip(edges, edges[1:]) if b.id not in {o.id for o in static.successors(a)}}


def _different_roads(context, prefs: Preferences, kept: list[Candidate], wanted: int, horizon: float,
                     base: RouteMetrics, scales: ReferenceScales, replay, budget, rejected: list[Rejection],
                     ) -> tuple[list[Candidate], Choices]:
    """Up to ``wanted`` routes on other roads than ``kept``, and what stands in the way of more."""
    target = len(_distinct(kept, prefs.max_overlap)) + wanted
    if not wanted:
        return [], Choices(target, target)
    began = time.perf_counter()
    fits: list[Candidate] = []
    beyond: list[tuple[float, RouteEvaluation]] = []
    known = {c.path.edges for c in kept}
    banned: set[EdgeId] = set()
    out_of_time = False
    look = max(horizon, LOOK_BEYOND * base.drive_s, base.drive_s + LOOK_BEYOND_S)
    for _ in range(BANNED_TURN_ROUNDS + 1):
        if budget() <= 0:
            out_of_time = True
            break
        plateaus = plateaus_between(context, banned)
        if plateaus is None:
            break
        broken: set[EdgeId] = set()
        for proposal in plateaus.proposals(look)[:MAX_REPLAYS]:
            if budget() <= 0:
                out_of_time = True
                break
            if proposal.path.edges in known:
                continue
            known.add(proposal.path.edges)
            turns = _forbidden_turns(context, proposal.path)
            if turns:
                broken |= turns
                continue
            drive = replay(proposal.path)
            if drive.problems:
                rejected.append(Rejection("alternative", f"failed verification: {drive.problems[0]}", drive.metrics))
            elif drive.metrics.drive_s > horizon + 1e-6:
                beyond.append((drive.metrics.drive_s - base.drive_s, drive))
            else:
                fits.append(Candidate(("alternative",), proposal.path, drive,
                                      objective(drive.metrics, prefs.weights, scales), True, 0.0))
        if not broken or out_of_time:
            break
        banned |= broken

    seconds = time.perf_counter() - began
    taken: list[Candidate] = []
    best = min((c.objective.value for c in kept if c.objective.rankable), default=None)

    def closeness(c: Candidate) -> float:
        return max(overlap(c.evaluation, k.evaluation) for k in (*kept, *taken))

    def price(c: Candidate, shared: float) -> float:
        # Without a comparable score (unknown fog), extra driving decides.
        worse = c.objective.value / best - 1.0 if c.objective.rankable and best else c.metrics.drive_s / base.drive_s - 1.0
        return worse + OVERLAP_COST * shared

    near: dict[int, float] = {id(c): closeness(c) for c in fits}
    while len(taken) < wanted:
        options = [c for c in fits if near[id(c)] <= prefs.max_overlap]
        if not options:
            break
        pick = min(options, key=lambda c: price(c, near[id(c)]))
        fits.remove(pick)
        taken.append(replace(pick, search_s=seconds))
        for c in fits:
            near[id(c)] = max(near[id(c)], overlap(c.evaluation, pick.evaluation))
    for c in fits:
        rejected.append(Rejection("alternative", f"{near[id(c)]:.0%} overlap with a route already chosen"
                                  if near[id(c)] > prefs.max_overlap else "other different roads were better",
                                  c.metrics))
    found = target - wanted + len(taken)
    if len(taken) == wanted:
        return taken, Choices(target, found)
    new = [extra for extra, drive in beyond
           if all(overlap(drive, k.evaluation) <= prefs.max_overlap for k in (*kept, *taken))]
    for extra in sorted(new)[:3]:
        rejected.append(Rejection("alternative", f"exceeds the detour limit: {extra / 60:.0f} min longer than the"
                                  " fastest route"))
    reason = "time" if out_of_time else "detour_limit" if new else "similar_only" if fits or beyond else "no_other_road"
    return taken, Choices(target, found, reason, min(new) if new and not out_of_time else None)


def generate_alternatives(context: SearchContext, preferences: Preferences = Preferences()) -> AlternativesResult:
    prefs = preferences
    began = time.perf_counter()
    deadline = began + prefs.total_timeout_s
    timings: dict = {}
    rejected: list[Rejection] = []
    warnings: set[str] = set()

    def budget(cap: float = prefs.search_timeout_s) -> float:
        if context.cancelled():
            return 0.0
        return max(0.0, min(cap, deadline - time.perf_counter()))

    def replay(path: PathResult) -> RouteEvaluation:
        return evaluate_route(context.graph, path, context.start, context.travel_time,
                              context.exposure, policy=context.policy)

    # 1. Baseline: fastest by drive time (exact when nothing else depends on the clock).
    time_only = ObjectiveWeights(time=1.0)
    unit = ReferenceScales(1.0, 1.0, 1.0)
    fastest = search_route(context, time_only, unit, time_resolution_s=prefs.time_resolution_s,
                           timeout_s=budget())
    timings["fastest_s"] = round(fastest.stats.seconds, 3)
    if fastest.path.status != "ok":
        return AlternativesResult(fastest.path.status, (), (), None, None, timings, fastest.path.warnings)
    base_eval = replay(fastest.path)
    if not base_eval.valid:
        raise AssertionError(f"fastest route failed verification: {base_eval.problems}")
    base = base_eval.metrics
    exposure_ref = prefs.exposure_ref
    if exposure_ref is None:
        exposure_ref = base.exposure if base.exposure else 1.0
        if base.exposure is None:
            warnings.add("fastest route has unknown exposure; exposure scale set to 1")
    scales = ReferenceScales.from_baseline(base, exposure_ref)
    horizon = max(prefs.detour.limit_s(base), 1.0)  # a trip whose ends snap together still gets a horizon
    warnings.update(fastest.path.warnings)

    def limits(role: str) -> dict:
        if not applies(context):
            return {}
        return {"tolerance": FORECAST_TOLERANCE.get(role, 0.0), "max_labels": FORECAST_MAX_LABELS}

    raw: list[tuple[str, object]] = [("fastest", fastest)]
    profiles = [
        ("lowest_exposure", ObjectiveWeights(time=TIE_BREAK, exposure=1.0)),
        ("balanced", prefs.weights),
        ("shortest", ObjectiveWeights(time=TIE_BREAK, distance=1.0)),
    ]
    # Balanced first: when its route has no exposure at all and its weights
    # rank time above exposure-equivalent time (no distance weight, and
    # exposure * TIE_BREAK <= time), it is also the least-exposure route:
    # a route with less J_low would have less J_balanced too. Then the
    # lowest-exposure search is skipped.
    done: dict = {}
    for role, weights in (profiles[1], profiles[0], profiles[2]):
        if role == "lowest_exposure" and base.exposure == 0:
            done[role] = fastest  # the fastest route is already clear
            continue
        if role == "lowest_exposure" and _balanced_is_lowest(done.get("balanced"), prefs.weights, replay):
            done[role] = done["balanced"]
            timings["lowest_exposure_s"] = 0.0
            continue
        result = search_route(context, weights, scales, time_resolution_s=prefs.time_resolution_s,
                              max_duration_s=horizon, timeout_s=budget(), **limits(role))
        timings[f"{role}_s"] = round(result.stats.seconds, 3)
        done[role] = result
    raw.extend((role, done[role]) for role, _ in profiles)

    pareto_paths = []
    if prefs.pareto and budget() > 0:
        front = pareto_routes(context, max_duration_s=horizon, time_resolution_s=prefs.pareto_resolution_s,
                              timeout_s=budget())
        timings["pareto_s"] = round(front.stats.seconds, 3)
        warnings.update(w for w in front.warnings if "Pareto" in w)
        pareto_paths = [(r.path, not front.stats.exact) for r in front.routes]

    # 3. Independent verification.
    verified: list[Candidate] = []

    def add(role: str, path: PathResult, approximate: bool, seconds: float, gap: float | None = None) -> None:
        evaluation = replay(path)
        if evaluation.problems:
            rejected.append(Rejection(role, f"failed verification: {evaluation.problems[0]}", evaluation.metrics))
            return
        if evaluation.metrics.drive_s > horizon + 1e-6:
            rejected.append(Rejection(role, "exceeds the detour limit", evaluation.metrics))
            return
        verified.append(Candidate((role,), path, evaluation, objective(evaluation.metrics, prefs.weights, scales),
                                  approximate, seconds, gap=gap))

    for role, result in raw:
        if result.path.status != "ok":
            rejected.append(Rejection(role, f"no route ({result.path.status})"))
            continue
        approximate = not result.stats.exact or any(w.startswith("approximate") for w in result.path.warnings)
        # Only the balanced search minimises J itself.
        add(role, result.path, approximate, result.stats.seconds, result.stats.gap if role == "balanced" else None)
    for path, approximate in pareto_paths:
        add("pareto", path, approximate, 0.0)

    # 4. Merge identical routes, then filter by dominance and overlap.
    accepted: list[Candidate] = []
    for cand in verified:
        twin = next((i for i, a in enumerate(accepted) if a.path.edges == cand.path.edges), None)
        if twin is not None:
            a = accepted[twin]
            if cand.roles[0] not in a.roles:
                accepted[twin] = replace(a, roles=a.roles + cand.roles, approximate=a.approximate or cand.approximate,
                                         gap=a.gap if cand.gap is None else cand.gap)
            continue
        accepted.append(cand)

    kept: list[Candidate] = []
    order = sorted(accepted, key=lambda c: (min(ROLE_ORDER.index(r) for r in c.roles), c.metrics.drive_s))
    for cand in order:
        if "fastest" not in cand.roles:
            better = next((k for k in kept if _dominates(k, cand)), None)
            if better is not None:
                rejected.append(Rejection("/".join(cand.roles), f"dominated by {'/'.join(better.roles)}",
                                          cand.metrics))
                if "lowest_exposure" in cand.roles:  # the dominating route has no more exposure
                    i = kept.index(better)
                    kept[i] = replace(better, roles=better.roles + ("lowest_exposure",))
                continue
            close = max(((overlap(cand.evaluation, k.evaluation), k) for k in kept), key=lambda x: x[0],
                        default=(0.0, None))
            # The lowest-exposure route is always offered, however similar. The
            # balanced one is the answer to what was asked: similar roads are no
            # reason to drop it for a route that scores worse.
            wanted_anyway = "lowest_exposure" in cand.roles or (
                "balanced" in cand.roles and cand.objective.rankable and close[1] is not None and (
                    not close[1].objective.rankable
                    or cand.objective.value < (1.0 - SIMILAR_SCORE) * close[1].objective.value))
            if close[0] > prefs.max_overlap and not wanted_anyway:
                rejected.append(Rejection("/".join(cand.roles),
                                          f"{close[0]:.0%} overlap with {'/'.join(close[1].roles)}", cand.metrics))
                continue
        kept.append(cand)

    # 5. Different roads. 6. Why there are no more.
    started = time.perf_counter()
    wanted = prefs.extra_alternatives
    if prefs.max_routes is not None:
        wanted = min(wanted, prefs.max_routes - len(_distinct(kept, prefs.max_overlap)))
    extras, choices = _different_roads(context, prefs, kept, max(0, wanted), horizon, base, scales, replay, budget,
                                       rejected)
    kept += extras
    if prefs.extra_alternatives:
        timings["alternatives_search_s"] = round(time.perf_counter() - started, 3)
        if choices.reason == "time":
            warnings.add("time budget exhausted before all alternatives were searched")
    if prefs.max_routes is not None and len(kept) > prefs.max_routes:
        kept, dropped = _most_useful(kept, prefs.max_routes, prefs.max_overlap)
        rejected.extend(Rejection("/".join(c.roles), f"not among the {prefs.max_routes} most useful routes", c.metrics)
                        for c in dropped)

    units = context.exposure.units
    final = []
    for cand in kept:
        m = cand.metrics
        change = None if m.exposure is None or base.exposure is None else m.exposure - base.exposure
        cand = replace(cand, extra_s=m.drive_s - base.drive_s, extra_m=m.length_m - base.length_m,
                       exposure_change=change)
        final.append(replace(cand, explanation=_explain(cand, units)))

    if any(c.approximate for c in final):
        warnings.add("approximate: some candidates come from time-bucketed or truncated searches")
    warnings.add("candidates come from weighted searches; not every Pareto-optimal route is guaranteed")
    timings["total_s"] = round(time.perf_counter() - began, 3)
    timings["bounds_s"] = round(context.stats.bound_seconds, 3)
    return AlternativesResult("ok", tuple(final), tuple(rejected), scales, horizon, timings,
                              tuple(sorted(warnings)), choices)
