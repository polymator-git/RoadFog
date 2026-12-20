"""Hard constraints: which edges and transitions a vehicle may use.

Based only on mapped OSM tags plus caller-supplied closures. An allowed
verdict means "no known prohibition", not a guarantee of legality.
"""

import re
from datetime import datetime
from typing import Sequence

from .graph import RoadGraph
from .schemas import Closure, EdgeId, RoadEdge, RoadNode, VehicleProfile, Verdict

MODE_TAGS = {
    "motorcar": ("motorcar", "motor_vehicle", "vehicle", "access"),
    "motorcycle": ("motorcycle", "motor_vehicle", "vehicle", "access"),
    "hgv": ("hgv", "motor_vehicle", "vehicle", "access"),
    "bus": ("bus", "motor_vehicle", "vehicle", "access"),
}
DENIED = {
    "no", "private", "agricultural", "forestry", "military", "emergency",
    "delivery", "customers", "permit",
}
# Names in a restriction's ``except`` tag that exempt each mode.
EXEMPTIONS = {
    "motorcar": {"motorcar", "motor_vehicle"},
    "motorcycle": {"motorcycle", "motor_vehicle"},
    "hgv": {"hgv", "motor_vehicle"},
    "bus": {"bus", "psv", "motor_vehicle"},
}
PERMITTED = {"yes", "permissive", "designated", "official", "public"}
NON_ROAD_CLASSES = {
    "footway", "path", "pedestrian", "cycleway", "bridleway", "steps",
    "corridor", "construction", "proposed", "platform", "abandoned", "raceway",
}
OPEN_BARRIERS = {"cattle_grid", "toll_booth", "border_control", "entrance", "no"}
DIMENSIONS = (
    ("maxheight", "height_m"),
    ("maxwidth", "width_m"),
    ("maxlength", "length_m"),
    ("maxweight", "weight_t"),
)


def _values(raw) -> set[str]:
    """Split merged or semicolon-separated tag values."""
    if raw is None:
        return set()
    items = raw if isinstance(raw, (list, tuple)) else [raw]
    return {part.strip().lower() for item in items for part in str(item).split(";")}


def parse_limit(raw: str) -> float | None:
    """Parse a metric or feet/inches OSM limit; ``None`` if unrecognised."""
    text = raw.strip().lower()
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|t)?", text)
    if match:
        return float(match[1])
    match = re.fullmatch(r"(\d+)'\s*(?:(\d+(?:\.\d+)?)\")?", text)
    if match:
        return int(match[1]) * 0.3048 + float(match[2] or 0) * 0.0254
    return None


class FeasibilityPolicy:
    def __init__(
        self,
        profile: VehicleProfile = VehicleProfile(),
        closures: Sequence[Closure] = (),
        *,
        allow_destination_only: bool = False,
        allow_u_turns: bool = False,
        reject_unverifiable: bool = False,
    ):
        if profile.mode not in MODE_TAGS:
            raise ValueError(f"unsupported vehicle mode: {profile.mode}")
        self.profile = profile
        self.closures = tuple(closures)
        self.allow_destination_only = allow_destination_only
        self.allow_u_turns = allow_u_turns
        self.reject_unverifiable = reject_unverifiable

    def _access(self, tags) -> tuple[list[str], list[str]]:
        """Apply the most specific access tag that is present."""
        reasons, warnings = [], []
        for key in MODE_TAGS[self.profile.mode]:
            values = _values(tags.get(key))
            if not values:
                continue
            denied = values & DENIED
            if denied:
                reasons.append(f"{key}={sorted(denied)[0]}")
            elif "destination" in values and not self.allow_destination_only:
                reasons.append(f"{key}=destination")
            elif values - PERMITTED - {"destination"}:
                (reasons if self.reject_unverifiable else warnings).append(
                    f"unrecognised {key} value"
                )
            break
        if any(f"{key}:conditional" in tags for key in MODE_TAGS[self.profile.mode]):
            (reasons if self.reject_unverifiable else warnings).append(
                "conditional access not evaluated"
            )
        return reasons, warnings

    def check_edge(self, edge: RoadEdge, at: datetime | None = None) -> Verdict:
        reasons, warnings = self._access(edge.tags)
        if edge.road_class in NON_ROAD_CLASSES:
            reasons.append(f"non-road class {edge.road_class}")

        for tag, attribute in DIMENSIONS:
            size = getattr(self.profile, attribute)
            if size is None:
                continue
            for raw in _values(edge.tags.get(tag)):
                if raw in {"none", "default"}:
                    continue
                limit = parse_limit(raw)
                if limit is None:
                    (reasons if self.reject_unverifiable else warnings).append(
                        f"unparsed {tag}"
                    )
                elif size > limit:
                    reasons.append(f"vehicle exceeds {tag}={raw}")

        for closure in self.closures:
            if (
                edge.id in closure.edge_ids or closure.way_ids.intersection(edge.way_ids)
            ) and closure.active_at(at):
                reasons.append(closure.reason)

        return Verdict(not reasons, tuple(reasons), tuple(warnings))

    def check_node(self, node: RoadNode, at: datetime | None = None) -> Verdict:
        reasons, warnings = [], []
        barriers = _values(node.tags.get("barrier"))
        if barriers - OPEN_BARRIERS:
            # A gate or similar blocks unless access is explicitly granted.
            explicit = next(
                (
                    _values(node.tags.get(key))
                    for key in MODE_TAGS[self.profile.mode]
                    if node.tags.get(key) is not None
                ),
                set(),
            )
            if not explicit & PERMITTED:
                reasons.append(f"barrier={sorted(barriers)[0]}")
        for closure in self.closures:
            if node.id in closure.node_ids and closure.active_at(at):
                reasons.append(closure.reason)
        return Verdict(not reasons, tuple(reasons), tuple(warnings))

    def check_turn(self, graph: RoadGraph, incoming: RoadEdge, outgoing: RoadEdge) -> Verdict:
        """Turn restrictions only; see ``check_transition`` for everything."""
        via = incoming.id.v
        reversal = outgoing.id.v == incoming.id.u
        for r in graph.restrictions_at.get(via, ()):
            if r.mode not in (None, self.profile.mode) or r.except_modes & EXEMPTIONS[self.profile.mode]:
                continue
            if r.from_way not in incoming.way_ids:
                continue
            onto_target = r.to_way in outgoing.way_ids
            if r.from_way == r.to_way and r.turn.endswith("u_turn"):
                onto_target = onto_target and reversal
            if (r.kind == "no" and onto_target) or (r.kind == "only" and not onto_target):
                return Verdict(False, (f"turn restriction {r.turn or r.kind}",))
        return Verdict(True)

    def check_transition(
        self,
        graph: RoadGraph,
        incoming: RoadEdge,
        outgoing: RoadEdge,
        at: datetime | None = None,
    ) -> Verdict:
        """May the vehicle continue from ``incoming`` onto ``outgoing``?

        Does not re-check ``outgoing`` itself; use ``check_edge`` for that.
        """
        if incoming.id.v != outgoing.id.u:
            return Verdict(False, ("edges are not connected",))
        node = self.check_node(graph.nodes[outgoing.id.u], at)
        if not node.allowed:
            return node
        turn = self.check_turn(graph, incoming, outgoing)
        if not turn.allowed:
            return turn
        if not self.allow_u_turns and self._is_u_turn(incoming.id, outgoing.id):
            # Permitted only where there is no other way to continue.
            for other in graph.out_edges(incoming.id.v):
                if (
                    not self._is_u_turn(incoming.id, other.id)
                    and self.check_edge(other, at).allowed
                    and self.check_turn(graph, incoming, other).allowed
                ):
                    return Verdict(False, ("u-turn",))
        return Verdict(True, warnings=node.warnings)

    @staticmethod
    def _is_u_turn(incoming: EdgeId, outgoing: EdgeId) -> bool:
        return outgoing.v == incoming.u
