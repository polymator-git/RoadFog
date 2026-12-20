"""What a plan's result means, as facts a client can show.

Two parts of the API response are built here: each route's ``fog_stretches``
and the ``recommendation``. Both restate numbers the plan already holds;
nothing is estimated here, and nothing says a route is safe.
"""

from .geo import edge_profile, point_at
from .visibility import STATION_FOG_LIKELY, band

# Stretches are cut by the visibility bands of ``pathfinding.visibility``
# (IMD fog categories) whenever the forecast gives a visibility. Only exposure
# without one falls back to its rate: the synthetic intensity (0 to 1) at
# these shares, named like the bands.
LEVELS = ((2 / 3, "dense"), (1 / 3, "moderate"), (0.05, "shallow"))
SPEED_NOTE = ("Slower driving in low visibility is a provisional assumption of this service, not an official or "
              "recommended speed.")
EPSILON = 1e-9


def fog_level(cost: float | None, seconds: float, absolute: bool, prediction=None) -> str | None:
    """A band id of ``pathfinding.visibility`` (``clear`` ... ``very_dense``) or
    ``unknown``; ``None`` when neither a visibility nor a fixed scale says."""
    if cost is None:
        return "unknown"
    if prediction is not None and prediction.visibility_m is not None:
        return band(prediction.visibility_m).id
    if prediction is not None and prediction.coverage == "model_prediction" and prediction.risk_score is not None:
        # P(visibility < 1 km): density unknown, so likely fog is the least of the fog bands.
        return "shallow" if prediction.risk_score >= 100 * STATION_FOG_LIKELY else "clear"
    if not absolute:
        return None
    rate = cost / seconds if seconds > 0 else 0.0
    return next((name for least, name in LEVELS if rate >= least), "clear")


def fog_stretches(graph, evaluation, predictions, offsets, *, synthetic: bool, stale: bool, iso) -> list[dict]:
    """The route cut into runs of one fog level, at the times they are driven.

    ``predictions``: the point forecast per traversal (or ``None``);
    ``offsets``: where each traversal starts in the route's geometry."""
    absolute = "fog-seconds" in evaluation.exposure_units
    out: list[dict] = []
    metres = 0.0
    for k, t in enumerate(evaluation.traversals):
        p = predictions[k] if predictions is not None else None
        level = fog_level(t.exposure.cost, t.duration_s, absolute, p)
        edge = graph.edges[t.edge_id]
        profile = edge_profile(edge.geometry)
        end = point_at(edge.geometry, profile, t.end_fraction)
        status = "unavailable" if level == "unknown" else "synthetic" if synthetic else "stale" if stale else "current"
        if not out or out[-1]["level"] != level:
            begin = point_at(edge.geometry, profile, t.start_fraction)
            out.append({"level": level, "start": [round(begin.lat, 6), round(begin.lon, 6)], "end": None,
                        "start_m": round(metres, 1), "end_m": None, "entry": iso(t.entry_time), "exit": None,
                        "duration_s": 0.0, "exposure": None if level == "unknown" else 0.0,
                        "minimum_visibility_m": None, "source": t.exposure.source, "data_status": status,
                        "geometry_start": offsets[k] if offsets else None})
        run = out[-1]
        metres += t.length_m
        run["end"] = [round(end.lat, 6), round(end.lon, 6)]
        run["end_m"], run["exit"] = round(metres, 1), iso(t.exit_time)
        run["duration_s"] = round(run["duration_s"] + t.duration_s, 2)
        if level != "unknown":
            run["exposure"] = round(run["exposure"] + t.exposure.cost, 3)
        if p is not None and p.visibility_m is not None:
            least = run["minimum_visibility_m"]
            run["minimum_visibility_m"] = round(p.visibility_m if least is None else min(least, p.visibility_m))
        if p is not None and p.confidence is not None:  # only when the model gives one
            run["confidence"] = min(run.get("confidence", 1.0), p.confidence)
    return out


def _minutes(seconds: float) -> str:
    minutes = round(abs(seconds) / 60)
    if minutes < 60:
        return "under a minute" if minutes == 0 else f"{minutes} min"
    return f"{minutes // 60} h" + (f" {minutes % 60} min" if minutes % 60 else "")


def choices(alternatives, allowed_minutes: float | None) -> dict | None:
    """How many different routes there are and, if fewer than asked for, the actual reason."""
    c = None if alternatives is None else alternatives.choices
    if c is None:
        return None
    limit = None if allowed_minutes is None else f"{allowed_minutes:g} min"
    message = {
        None: None,
        "detour_limit": f"The next different road takes {_minutes(c.next_extra_s or 0.0)} longer than the fastest"
                        f" route, more than {'the ' + limit if limit else 'the extra driving'} you allowed.",
        "similar_only": "The other ways found use mostly the same roads.",
        "no_other_road": "No other through road connects these places in the area searched.",
        "time": "The search ran out of time before it had looked at every other road.",
    }[c.reason]
    return {"wanted": c.wanted, "found": c.found, "reason": c.reason, "message": message,
            "next_extra_s": None if c.next_extra_s is None else round(c.next_extra_s, 1)}


def recommendation(plan, recommended: int | None, forecast: dict | None, slowed: bool, resolution_s: float,
                   iso) -> dict:
    """Why ``plan.routes[recommended]`` comes first, and how far to trust that."""
    routes = [r for r in plan.routes if "leave_now" not in r.roles]
    out: dict = {"route": None if recommended is None else f"r{recommended}", "reasons": [], "cautions": []}
    reasons, cautions = out["reasons"], out["cautions"]
    stale = bool(forecast and forecast["stale"])
    if stale:
        cautions.append("The fog shown comes from an older forecast, because the latest one could not be loaded.")
    if recommended is None:
        reasons.append("No route is recommended: the forecast is out of date, and the fog may have changed since."
                       if stale else
                       "No route is recommended: the fog on them is not known well enough to compare.")
        return out
    best = plan.routes[recommended]
    m, fastest = best.candidate.metrics, next((r for r in routes if "fastest" in r.roles), None)
    if fastest is not None and fastest is not best:
        base = fastest.candidate.metrics
        avoided = None if base.exposure is None or m.exposure is None else base.exposure - m.exposure
        extra_s, extra_m = m.drive_s - base.drive_s, m.length_m - base.length_m
        out["versus_fastest"] = {
            "extra_drive_s": round(extra_s, 1), "extra_m": round(extra_m, 1),
            "exposure_avoided": None if avoided is None else round(avoided, 2),
            "exposure_avoided_ratio": round(avoided / base.exposure, 3) if avoided is not None and base.exposure
            else None}
        way = f"{_minutes(extra_s)} longer and {abs(extra_m) / 1000:.1f} km {'farther' if extra_m >= 0 else 'shorter'}"
        if avoided is None:
            reasons.append(f"It is {way} than the fastest route, whose fog is not fully known.")
        elif base.exposure and avoided > 0:
            reasons.append(f"It is {way} than the fastest route and has {avoided / base.exposure:.0%} less predicted "
                           "fog exposure.")
        else:
            reasons.append(f"It is {way} than the fastest route, and scores better on your preferences.")
    elif fastest is best:
        out["versus_fastest"] = None
        others = [r.candidate.metrics.exposure for r in routes if r is not best]
        clearer = [x for x in others if x is not None and m.exposure is not None and x < m.exposure - EPSILON]
        if not others:
            reasons.append("It is the fastest route, and no other route found was different enough to offer.")
        elif clearer:
            reasons.append("It is the fastest route. Others have less predicted fog, but not enough to make up for "
                           "the extra driving at your preferences.")
        else:
            reasons.append("It is the fastest route, and none of the others has less predicted fog exposure.")

    d = plan.departure_result
    if d is not None and d.best is not None and d.leave_now is not None and d.best.evaluation and d.leave_now.evaluation:
        now, then = d.leave_now.evaluation.metrics, d.best.evaluation.metrics
        later = d.best.wait_s > 0
        known = now.exposure is not None and then.exposure is not None
        out["departure"] = {
            "later_is_better": later, "best": iso(d.best.departure), "wait_s": round(d.best.wait_s, 1),
            "exposure_avoided": round(now.exposure - then.exposure, 2) if known else None,
            "arrival_change_s": round((d.best.evaluation.arrival - d.leave_now.evaluation.arrival).total_seconds(), 1)}
        if not later:
            reasons.append("Of the departure times compared, the earliest is best: waiting does not lower the "
                           "predicted exposure enough.")
        elif known and now.exposure and then.exposure < now.exposure:
            reasons.append(f"Leaving {_minutes(d.best.wait_s)} later has {1 - then.exposure / now.exposure:.0%} less "
                           "predicted fog exposure than leaving at the earliest time.")
        else:
            reasons.append(f"Leaving {_minutes(d.best.wait_s)} later scores better on your preferences.")

    gap = best.candidate.gap
    out["search"] = {"exact": not best.candidate.approximate, "proven_gap": None if gap is None else round(gap, 4),
                     "time_buckets_s": resolution_s or None,
                     "departures_complete": None if d is None else not d.stats.truncated}
    if best.candidate.approximate:
        cautions.append("Some shortcuts were taken to answer in time, so a slightly better route may exist.")
    unknown = sum(t.length_m for t in best.candidate.evaluation.traversals if t.exposure.status != "ok")
    out["unknown_m"] = round(unknown, 1)
    if unknown:
        cautions.append(f"The forecast is missing for {unknown / 1000:.1f} km of this route.")
    if slowed:
        cautions.append(SPEED_NOTE)
    return out
