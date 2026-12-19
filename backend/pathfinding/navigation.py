"""Poll-based trip monitoring: ``/api/v1/navigation``.

A client starts a session with an ordinary route request, then reports its
position. The server replans from there when the forecast may have moved on
(``REFRESH_S``) or the vehicle has left the planned road (``OFF_ROUTE_M``),
and otherwise returns the current plan. Driving along the plan never triggers
a replan by itself: a full plan takes seconds of CPU.

Sessions live in this process's memory: they end with it, and with several
workers a client must keep reaching the same one. They expire after
``IDLE_S`` without contact and at most ``MAX_SESSIONS`` exist at once. Plans
run in the same slots, with the same timeouts and cancellation, as
``/optimize-route``.
"""

import threading
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import AwareDatetime, BaseModel, Field

from . import api
from .geo import LocalProjection
from .optimizer import RoutingEngine
from .schemas import Coordinate

REFRESH_S = 300.0
OFF_ROUTE_M = 250.0
OFF_ROUTE_GAP_S = 15.0  # between attempts while off the road, so no plan per report
IDLE_S = 2 * 3600.0
MAX_SESSIONS = 200

router = APIRouter(prefix="/api/v1/navigation", tags=["navigation"])


class NavigationStartIn(BaseModel):
    route: api.OptimizeRouteRequest
    simulated: bool = True


class NavigationLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    timestamp: AwareDatetime
    force_reroute: bool = False


class _Session:
    def __init__(self, route: api.OptimizeRouteRequest, simulated: bool, plan: dict, now: datetime):
        self.route, self.simulated, self.plan = route, simulated, plan
        self.current = route.origin
        self.planned_at = self.seen = now
        self.reported_at: datetime | None = None  # client clock of the last position
        self.updates = 0
        self.replanning = False


_sessions: dict[str, _Session] = {}
_lock = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _get(session_id: str) -> _Session:
    """The live session; call with ``_lock`` held."""
    session = _sessions.get(session_id)
    if session is None or (_now() - session.seen).total_seconds() > IDLE_S:
        _sessions.pop(session_id, None)
        raise HTTPException(404, {"code": "navigation_not_found", "message": "navigation session not found"})
    session.seen = _now()
    return session


def _with_geometry(route: api.OptimizeRouteRequest, **update) -> api.OptimizeRouteRequest:
    options = {"include_geometry": True, **update.pop("options", {})}
    return route.model_copy(update={**update, "options": route.options.model_copy(update=options)})


def _followed(plan: dict) -> list | None:
    """Geometry of the route being driven: the recommended one, else the first."""
    routes = plan.get("routes") or []
    chosen = next((r for r in routes if r.get("id") == plan.get("recommended")), routes[0] if routes else None)
    return chosen.get("geometry") if chosen else None


def distance_to_line_m(point: Coordinate, line) -> float:
    """Metres from ``point`` to a polyline of ``[lat, lon]`` pairs."""
    flat = LocalProjection(point)
    spots = [Coordinate(*p) for p in line]
    if len(spots) == 1:
        spots *= 2
    return min(float(flat.distance_to_segment(point.lat, point.lon, a, b)) for a, b in zip(spots, spots[1:]))


@router.post("/start")
async def start(body: NavigationStartIn, engine: RoutingEngine = Depends(api.get_engine)):
    """Plan a trip and open a session that follows it.

    ``simulated`` marks positions that do not come from a real device; every
    response repeats it."""
    route = _with_geometry(body.route)
    plan = await api._run_limited(lambda cancel: api.optimize(route, engine, cancel),
                                  route.options.time_budget_s + api.GRACE_S)
    session_id, now = uuid.uuid4().hex, _now()
    with _lock:
        for key in [k for k, s in _sessions.items() if (now - s.seen).total_seconds() > IDLE_S]:
            del _sessions[key]
        if len(_sessions) >= MAX_SESSIONS:
            raise HTTPException(503, {"code": "navigation_full", "message": "too many active navigation sessions"})
        _sessions[session_id] = _Session(route, body.simulated, plan, now)
    return {"session_id": session_id, "simulated": body.simulated, "rerouted": False,
            "poll_interval_s": REFRESH_S, "route": plan,
            "warning": "SIMULATED LOCATION" if body.simulated else None}


@router.post("/{session_id}/location")
async def location(session_id: str, body: NavigationLocationIn, engine: RoutingEngine = Depends(api.get_engine)):
    """Report a position; replans from it when due."""
    point = api.Point(lat=body.lat, lon=body.lon)
    when = body.timestamp.astimezone(timezone.utc)

    def answer(session, rerouted, reason):
        return {"session_id": session_id, "simulated": session.simulated, "rerouted": rerouted,
                "reason": reason, "remaining_route": session.plan}

    with _lock:
        session = _get(session_id)
        if session.reported_at is not None and when < session.reported_at:
            return answer(session, False, "out_of_order_position")
        session.current, session.reported_at = point, when
        line = _followed(session.plan)
        since = (when - session.planned_at).total_seconds()
        reason = ("forced" if body.force_reroute
                  else "forecast_refresh" if since >= REFRESH_S
                  else "off_route" if since >= OFF_ROUTE_GAP_S and line and distance_to_line_m(point.coordinate(), line) > OFF_ROUTE_M
                  else None)
        if reason is None:
            return answer(session, False, "refresh_interval_not_reached")
        if session.replanning:
            return answer(session, False, "replan_in_progress")
        session.replanning = True
        route = _with_geometry(session.route, origin=point, departure_time=when, latest_departure=None,
                               arrival_deadline=None, options={"alternatives": min(1, session.route.options.alternatives)})
    try:
        plan = await api._run_limited(lambda cancel: api.optimize(route, engine, cancel),
                                      route.options.time_budget_s + api.GRACE_S)
        with _lock:
            session.planned_at = when
            if plan.get("status") != "ok":  # keep guiding along the last good plan
                return answer(session, False, f"replan_failed: {plan.get('status')}")
            session.route, session.plan = route, plan
            session.updates += 1
            return answer(session, True, reason)
    finally:
        with _lock:
            session.replanning = False


@router.get("/{session_id}")
def status(session_id: str):
    with _lock:
        session = _get(session_id)
        return {"session_id": session_id, "simulated": session.simulated, "current": session.current.model_dump(),
                "updates": session.updates, "route": session.plan, "poll_interval_s": REFRESH_S}


@router.delete("/{session_id}")
def stop(session_id: str):
    with _lock:
        _get(session_id)
        del _sessions[session_id]
    return {"session_id": session_id, "stopped": True}
