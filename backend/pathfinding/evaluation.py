"""Replay a path in clock time: t_(i+1) = t_i + travel_time(e_i, t_i).

This is also the independent verifier for search results: it recomputes
times, exposure and feasibility from the edge sequence alone.
"""

import math
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .costs import RouteMetrics
from .feasibility import FeasibilityPolicy
from .forecast import ExposureEstimate, ExposureEvaluator
from .graph import RoadGraph
from .schemas import EdgeId, PathResult
from .travel_time import TravelTimeProvider, seconds_between
from .traversal import validate_path


@dataclass(frozen=True)
class EdgeTraversal:
    edge_id: EdgeId
    entry_time: datetime  # UTC
    exit_time: datetime   # UTC
    start_fraction: float
    end_fraction: float
    length_m: float
    duration_s: float
    exposure: ExposureEstimate
    free_flow_s: float | None = None  # the same stretch at free flow; less than duration_s by fog slowing


@dataclass(frozen=True)
class RouteEvaluation:
    departure: datetime  # UTC
    arrival: datetime    # UTC
    traversals: tuple[EdgeTraversal, ...]
    metrics: RouteMetrics
    travel_time_source: str
    exposure_source: str
    exposure_units: str
    warnings: tuple[str, ...]
    problems: tuple[str, ...]  # feasibility violations found on replay
    # Driving seconds at free flow; less than ``metrics.drive_s`` by the fog slowdown.
    free_flow_s: float | None = None

    @property
    def valid(self) -> bool:
        return not self.problems


def evaluate_route(
    graph: RoadGraph,
    path: PathResult,
    departure: datetime,
    travel_time: TravelTimeProvider,
    exposure: ExposureEvaluator,
    *,
    policy: FeasibilityPolicy | None = None,
    wait_s: float = 0.0,
) -> RouteEvaluation:
    """Evaluate ``path`` leaving at ``departure`` (after ``wait_s`` of waiting).

    ``departure`` is when driving starts; it must be timezone-aware. Times are
    returned in UTC; convert for display at the API boundary.
    """
    if departure.utcoffset() is None:
        raise ValueError("departure must be timezone-aware")
    if path.status != "ok" or not path.edges:
        raise ValueError(f"cannot evaluate a path with status {path.status}")
    start = departure.astimezone(timezone.utc)
    last = len(path.edges) - 1
    elapsed = 0.0
    traversals, statuses, bases = [], Counter(), Counter()
    exposure_total = 0.0
    free_total = 0.0
    risk_seconds = getattr(travel_time, "risk_seconds", None)
    free_seconds = getattr(travel_time, "free_seconds", None)

    for i, edge_id in enumerate(path.edges):
        edge = graph.edges[edge_id]
        a = path.origin.fraction if i == 0 else 0.0
        b = path.destination.fraction if i == last else 1.0
        if b < a:
            raise ValueError(f"edge {edge_id}: destination lies before origin")
        duration = seconds_between(travel_time, edge, start + timedelta(seconds=elapsed), a, b)
        if not math.isfinite(duration) or duration < 0 or (duration == 0 and b > a):
            raise ValueError(f"edge {edge_id}: invalid traversal time {duration}")
        entry = start + timedelta(seconds=elapsed)
        elapsed += duration
        exit_ = start + timedelta(seconds=elapsed)
        weight = risk_seconds(edge, a, b, duration) if risk_seconds is not None else None
        estimate = (exposure.evaluate(edge, entry, exit_, a, b) if weight is None
                    else exposure.evaluate(edge, entry, exit_, a, b, weight_s=weight))
        free = free_seconds(edge, a, b) if free_seconds is not None else duration
        free_total += free
        statuses[estimate.status] += 1
        if estimate.cost is not None:
            exposure_total += estimate.cost
        if hasattr(travel_time, "speed_kph"):
            bases[travel_time.speed_kph(edge)[1]] += 1
        traversals.append(EdgeTraversal(edge_id, entry, exit_, a, b, (b - a) * edge.length_m, duration, estimate,
                                        free))

    warnings = list(graph.metadata.get("warnings", ()))
    if bases["class_default"]:
        warnings.append(f"{bases['class_default']} of {len(path.edges)} edges use default class speeds")
    if travel_time.source.startswith("free_flow"):
        warnings.append("estimated free-flow ETA; no live traffic")
    elif travel_time.source.startswith("visibility_adjusted"):
        warnings.append("ETA assumes slower driving where low visibility is forecast"
                        " (a design assumption, not measured speeds); no live traffic")
    unknown = {s: n for s, n in statuses.items() if s != "ok"}
    if unknown:
        status = "outside_horizon" if "outside_horizon" in unknown else "unavailable"
        warnings.append(f"exposure unknown on {sum(unknown.values())} edges ({', '.join(sorted(unknown))})")
    else:
        status = "ok"

    problems = ()
    if policy is not None:
        problems = tuple(validate_path(
            graph, policy, path.edges, entry_times=[t.entry_time for t in traversals]
        ))

    return RouteEvaluation(
        departure=start,
        arrival=start + timedelta(seconds=elapsed),
        traversals=tuple(traversals),
        metrics=RouteMetrics(
            drive_s=elapsed,
            length_m=sum(t.length_m for t in traversals),
            exposure=None if unknown else exposure_total,
            exposure_status=status,
            wait_s=wait_s,
        ),
        travel_time_source=travel_time.source,
        exposure_source=exposure.source,
        exposure_units=exposure.units,
        warnings=tuple(warnings),
        problems=problems,
        free_flow_s=free_total,
    )
