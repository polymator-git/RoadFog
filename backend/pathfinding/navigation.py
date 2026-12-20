"""Poll-based trip monitoring: ``/api/v1/navigation``.

A client starts a session with an ordinary route request, then reports its
position. The server replans from there when the forecast may have moved on
(``REFRESH_S``, unless the client turns it off) or the vehicle has left the
road it follows, and otherwise returns the current plan. Driving along the
plan never triggers a replan by itself: a full plan takes seconds of CPU.

A client that has already chosen a route sends its geometry (``follow``): the
session then starts without planning. Positions from a real receiver carry
their accuracy. GPS wanders, so leaving the road takes confirmation before a
replan: a fix counts as off the road only past a threshold that grows with its
stated accuracy (``off_route_threshold_m``); ``OFF_ROUTE_FIXES`` such fixes in a
row, spanning ``OFF_ROUTE_CONFIRM_S``, confirm it, and one fix back on the road
clears them. Fixes worse than ``POOR_ACCURACY_M`` decide nothing.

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
OFF_ROUTE_M = 250.0  # threshold for a fix without a stated accuracy
OFF_ROUTE_MIN_M = 50.0  # least threshold, however accurate the fix claims to be
OFF_ROUTE_ACCURACY_FACTOR = 2.5  # threshold per metre of stated accuracy (68% radius)
OFF_ROUTE_FIXES = 3  # consecutive off-road fixes that confirm leaving the road
OFF_ROUTE_CONFIRM_S = 10.0  # ... spanning at least this long
POOR_ACCURACY_M = 100.0  # fixes less accurate than this decide nothing
OFF_ROUTE_GAP_S = 15.0  # between attempts while off the road, so no plan per report
MAX_FOLLOW_POINTS = 50_000
IDLE_S = 2 * 3600.0
MAX_SESSIONS = 200

router = APIRouter(prefix="/api/v1/navigation", tags=["navigation"])


class NavigationStartIn(BaseModel):
    route: api.OptimizeRouteRequest
    # Positions do not come from a real receiver. Kept as the default for older clients.
    simulated: bool = True
    # ``[[lat, lon], ...]`` of the route already chosen: follow it, without planning at the start.
    follow: list[tuple[float, float]] | None = Field(default=None, min_length=2, max_length=MAX_FOLLOW_POINTS)
    # Replan every ``REFRESH_S`` for a newer forecast, even on the road.
    refresh_forecast: bool = True


class NavigationLocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    timestamp: AwareDatetime
    force_reroute: bool = False
    accuracy_m: float | None = Field(default=None, ge=0)  # 68% radius, as the Geolocation API states it
    heading_deg: float | None = Field(default=None, ge=0, lt=360)
    speed_mps: float | None = Field(default=None, ge=0)


def off_route_threshold_m(accuracy_m: float | None) -> float:
    """How far from the road a fix must be to count as off it."""
    if accuracy_m is None:
        return OFF_ROUTE_M
    return max(OFF_ROUTE_MIN_M, OFF_ROUTE_ACCURACY_FACTOR * accuracy_m)


class _Session:
    def __init__(self, route: api.OptimizeRouteRequest, simulated: bool, plan: dict | None, now: datetime,
                 follow: list | None = None, refresh: bool = True):
        self.route, self.simulated, self.plan = route, simulated, plan
        self.follow = follow  # geometry followed until a replan replaces it
        # The client sent the route it follows: it keeps its own copy, so a plan
        # is sent only with the answer that changes it.
        self.client_keeps_route = follow is not None
        self.refresh = refresh
        self.current = route.origin
        self.planned_at = self.seen = now
        self.reported_at: datetime | None = None  # client clock of the last position
        self.updates = 0
        self.replanning = False
        self.off_fixes = 0  # consecutive fixes off the road
        self.off_since: datetime | None = None  # the first of them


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


def _followed(plan: dict | None) -> list | None:
    """Geometry of the route being driven: the recommended one, else the first."""
    routes = (plan or {}).get("routes") or []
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
    """Open a session that follows a trip: the geometry in ``follow``, else a
    route planned now.

    ``simulated`` marks positions that do not come from a real device; every
    response repeats it."""
    route = _with_geometry(body.route)
    api.check_trip_size(route.origin.coordinate(), route.destination.coordinate())  # as every replan would
    if body.follow is not None:
        if any(not (-90 <= lat <= 90 and -180 <= lon <= 180) for lat, lon in body.follow):
            raise HTTPException(422, {"code": "invalid_follow", "message": "follow must be [lat, lon] points"})
        plan = None
    else:
        plan = await api._run_limited(lambda cancel: api.optimize(route, engine, cancel),
                                      route.options.time_budget_s + api.GRACE_S,
                                      long=api.is_long_trip(route.origin.coordinate(), route.destination.coordinate()))
    session_id, now = uuid.uuid4().hex, _now()
    with _lock:
        for key in [k for k, s in _sessions.items() if (now - s.seen).total_seconds() > IDLE_S]:
            del _sessions[key]
        if len(_sessions) >= MAX_SESSIONS:
            raise HTTPException(503, {"code": "navigation_full", "message": "too many active navigation sessions"})
        _sessions[session_id] = _Session(route, body.simulated, plan, now,
                                         [list(p) for p in body.follow] if body.follow else None,
                                         body.refresh_forecast)
    return {"session_id": session_id, "simulated": body.simulated, "rerouted": False,
            "poll_interval_s": REFRESH_S if body.refresh_forecast else None, "route": plan,
            "following": "given" if body.follow is not None else "planned",
            "warning": "SIMULATED LOCATION" if body.simulated else None}


@router.post("/{session_id}/location")
async def location(session_id: str, body: NavigationLocationIn, engine: RoutingEngine = Depends(api.get_engine)):
    """Report a position; replans from it when due."""
    point = api.Point(lat=body.lat, lon=body.lon)
    when = body.timestamp.astimezone(timezone.utc)

    track = {}

    def answer(session, rerouted, reason):
        return {"session_id": session_id, "simulated": session.simulated, "rerouted": rerouted,
                "reason": reason,
                "remaining_route": session.plan if rerouted or not session.client_keeps_route else None,
                "off_route_fixes": session.off_fixes, **track}

    with _lock:
        session = _get(session_id)
        if session.reported_at is not None and when < session.reported_at:
            return answer(session, False, "out_of_order_position")
        session.current, session.reported_at = point, when
        line = session.follow or _followed(session.plan)
        since = (when - session.planned_at).total_seconds()
        poor = body.accuracy_m is not None and body.accuracy_m > POOR_ACCURACY_M
        confirmed = False
        if line and not poor:
            away, threshold = distance_to_line_m(point.coordinate(), line), off_route_threshold_m(body.accuracy_m)
            track.update(distance_from_route_m=round(away, 1), off_route_threshold_m=round(threshold, 1))
            if away > threshold:
                if session.off_fixes == 0:
                    session.off_since = when
                session.off_fixes += 1
                confirmed = (session.off_fixes >= OFF_ROUTE_FIXES
                             and (when - session.off_since).total_seconds() >= OFF_ROUTE_CONFIRM_S)
            else:
                session.off_fixes, session.off_since = 0, None
        reason = ("forced" if body.force_reroute
                  else "off_route" if confirmed and since >= OFF_ROUTE_GAP_S
                  else "forecast_refresh" if session.refresh and since >= REFRESH_S
                  else None)
        if reason is None:
            return answer(session, False, "poor_accuracy" if poor
                          else "off_route_retry_pending" if confirmed
                          else "off_route_unconfirmed" if session.off_fixes
                          else "on_route" if line else "refresh_interval_not_reached")
        if session.replanning:
            return answer(session, False, "replan_in_progress")
        session.replanning = True
        route = _with_geometry(session.route, origin=point, departure_time=when, latest_departure=None,
                               arrival_deadline=None, options={"alternatives": min(1, session.route.options.alternatives)})
    try:
        plan = await api._run_limited(lambda cancel: api.optimize(route, engine, cancel),
                                      route.options.time_budget_s + api.GRACE_S,
                                      long=api.is_long_trip(route.origin.coordinate(), route.destination.coordinate()))
        with _lock:
            session.planned_at = when
            if plan.get("status") != "ok":  # keep guiding along the last good plan
                return answer(session, False, f"replan_failed: {plan.get('status')}")
            session.route, session.plan, session.follow = route, plan, None
            session.off_fixes, session.off_since = 0, None
            session.updates += 1
            return answer(session, True, reason)
    finally:
        with _lock:
            # Also after a refusal or a timeout: the next attempt waits OFF_ROUTE_GAP_S,
            # so a vehicle off the road does not start a full plan with every report.
            session.planned_at = max(session.planned_at, when)
            session.replanning = False


@router.get("/{session_id}")
def status(session_id: str):
    with _lock:
        session = _get(session_id)
        return {"session_id": session_id, "simulated": session.simulated, "current": session.current.model_dump(),
                "updates": session.updates, "route": session.plan, "following": session.follow is not None,
                "off_route_fixes": session.off_fixes, "poll_interval_s": REFRESH_S if session.refresh else None}


@router.delete("/{session_id}")
def stop(session_id: str):
    with _lock:
        _get(session_id)
        del _sessions[session_id]
    return {"session_id": session_id, "stopped": True}
