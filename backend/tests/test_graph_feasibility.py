from datetime import datetime, timedelta, timezone

import pytest

from conftest import build_town, coordinate, make_edge, midpoint
from pathfinding.feasibility import FeasibilityPolicy, parse_limit
from pathfinding.graph import RoadGraph
from pathfinding.schemas import (
    Closure, Coordinate, EdgeId, RoadNode, TurnRestriction, VehicleProfile,
)
from pathfinding.traversal import find_feasible_path, validate_path

CAR = FeasibilityPolicy()


def route(graph, a, b, policy=CAR, **kwargs):
    return find_feasible_path(graph, policy, a, b, **kwargs)


def ways(graph, result):
    return [graph.edges[e].way_ids[0] for e in result.edges]


def test_parallel_edges_keep_identity_and_geometry(town):
    straight, bent = town.edges[EdgeId(1, 2, 0)], town.edges[EdgeId(1, 2, 1)]
    assert town.nx_graph.number_of_edges(1, 2) == 2
    assert bent.length_m > straight.length_m
    assert len(bent.geometry) == 3
    # Snapping onto the bend selects that parallel road, not its twin.
    snaps = town.nearest_edges(Coordinate(28.002, 77.005), 50)
    assert {s.edge_id for s in snaps} == {EdgeId(1, 2, 1), EdgeId(2, 1, 1)}


def test_duplicate_edge_id_rejected():
    nodes = [RoadNode(1, 28.0, 77.0), RoadNode(2, 28.0, 77.01)]
    with pytest.raises(ValueError, match="duplicate"):
        RoadGraph(nodes, [make_edge(1, 2, 12), make_edge(1, 2, 12)])


def test_snap_reports_position_along_edge(town):
    snap = town.nearest_edges(Coordinate(28.0003, 77.0125), 100)[0]
    assert snap.edge_id in {EdgeId(2, 3, 0), EdgeId(3, 2, 0)}
    expected = 0.25 if snap.edge_id == EdgeId(2, 3, 0) else 0.75
    assert snap.fraction == pytest.approx(expected, abs=1e-3)
    assert snap.distance_m == pytest.approx(33.4, abs=0.5)


def test_route_is_connected_and_length_counts_partial_edges(town):
    result = route(town, midpoint(1, 4), midpoint(5, 6))
    assert result.status == "ok"
    assert ways(town, result) == [14, 45, 56]
    expected = (
        town.edges[result.edges[0]].length_m / 2
        + town.edges[result.edges[1]].length_m
        + town.edges[result.edges[2]].length_m / 2
    )
    assert result.length_m == pytest.approx(expected, rel=1e-3)
    assert validate_path(town, CAR, result.edges) == []


def test_one_way_is_respected(town):
    assert ways(town, route(town, midpoint(2, 3), midpoint(5, 6)))  # has options
    assert EdgeId(2, 5, 0) in town.edges and EdgeId(5, 2, 0) not in town.edges
    southbound = route(town, midpoint(4, 5), midpoint(2, 3))
    assert southbound.status == "ok" and 25 not in ways(town, southbound)


def test_destination_behind_origin_on_one_way_requires_a_loop(town):
    # Both points are on the one-way 2->5, destination upstream of origin.
    result = route(town, Coordinate(28.007, 77.01), Coordinate(28.003, 77.01))
    assert result.status == "ok"
    assert result.edges[0] == result.edges[-1] == EdgeId(2, 5, 0)
    assert len(result.edges) > 2
    assert validate_path(town, CAR, result.edges) == []


@pytest.mark.parametrize(
    "tags, allowed",
    [
        ({}, True),
        ({"access": "private"}, False),
        ({"motor_vehicle": "no"}, False),
        ({"access": "no", "motorcar": "yes"}, True),  # specific tag wins
        ({"access": "yes", "motor_vehicle": "private"}, False),
        ({"access": "destination"}, False),
    ],
)
def test_access_hierarchy(tags, allowed):
    assert CAR.check_edge(make_edge(1, 2, 12, tags=tags)).allowed is allowed


def test_private_road_is_avoided_and_not_snapped_to():
    town = build_town(edge_tags={14: {"access": "private"}})
    result = route(town, midpoint(1, 4), midpoint(5, 6))
    # The private road is 0 m away but unusable; the next usable road is >250 m.
    assert result.status == "origin_snap_failed"
    detour = route(town, coordinate(1), coordinate(4))
    assert detour.status == "ok" and 14 not in ways(town, detour)


def test_vehicle_dimensions():
    edge = make_edge(1, 2, 12, tags={"maxheight": "3.5", "maxweight": "7.5 t"})
    assert CAR.check_edge(edge).allowed
    tall = FeasibilityPolicy(VehicleProfile("hgv", height_m=4.0))
    heavy = FeasibilityPolicy(VehicleProfile("hgv", weight_t=10))
    assert not tall.check_edge(edge).allowed
    assert not heavy.check_edge(edge).allowed
    assert parse_limit("13'6\"") == pytest.approx(4.1148)


def test_unparsed_limit_is_flagged_or_rejected():
    edge = make_edge(1, 2, 12, tags={"maxheight": "low"})
    profile = VehicleProfile("hgv", height_m=3.0)
    lenient = FeasibilityPolicy(profile).check_edge(edge)
    assert lenient.allowed and "unparsed maxheight" in lenient.warnings
    assert not FeasibilityPolicy(profile, reject_unverifiable=True).check_edge(edge).allowed


def test_barrier_node_blocks_passage():
    gated = build_town(node_tags={2: {"barrier": "gate"}})
    result = route(gated, midpoint(1, 4), midpoint(3, 6))
    assert result.status == "ok"
    assert all(2 != gated.edges[e].id.v for e in result.edges[:-1])
    open_gate = build_town(node_tags={2: {"barrier": "gate", "motor_vehicle": "yes"}})
    assert CAR.check_node(open_gate.nodes[2]).allowed


def test_timed_closure():
    start = datetime(2026, 12, 18, 6, tzinfo=timezone.utc)
    closure = Closure(way_ids=frozenset({45}), start=start, end=start + timedelta(hours=2))
    policy = FeasibilityPolicy(closures=[closure])
    edge = build_town().edges[EdgeId(4, 5, 0)]
    assert policy.check_edge(edge, start - timedelta(seconds=1)).allowed
    assert not policy.check_edge(edge, start).allowed
    assert policy.check_edge(edge, start + timedelta(hours=2)).allowed
    assert not policy.check_edge(edge).allowed  # unknown time is conservative
    with pytest.raises(ValueError):
        policy.check_edge(edge, datetime(2026, 12, 18, 7))


def test_edge_closure_closes_one_direction_of_one_parallel_road(town):
    policy = FeasibilityPolicy(closures=[Closure(edge_ids=frozenset({EdgeId(1, 2, 0)}))])
    result = route(town, midpoint(1, 4), midpoint(2, 3), policy)
    assert result.status == "ok" and EdgeId(1, 2, 0) not in result.edges
    assert policy.check_edge(town.edges[EdgeId(2, 1, 0)]).allowed
    assert policy.check_edge(town.edges[EdgeId(1, 2, 1)]).allowed


def test_no_turn_restriction_depends_on_incoming_edge():
    # Coming from way 12 at node 2, turning onto way 23 is banned.
    town = build_town(restrictions=[TurnRestriction("no", 12, 2, 23, "no_straight_on")])
    banned = (EdgeId(1, 2, 0), EdgeId(2, 3, 0))
    allowed = (EdgeId(1, 2, 1), EdgeId(2, 3, 0))
    assert validate_path(town, CAR, banned)
    assert validate_path(town, CAR, allowed) == []
    result = route(town, midpoint(1, 4), midpoint(2, 3))
    assert result.status == "ok" and validate_path(town, CAR, result.edges) == []


def test_only_turn_restriction_and_vehicle_exemption():
    rule = TurnRestriction("only", 12, 2, 25, "only_left_turn", frozenset({"bus"}))
    town = build_town(restrictions=[rule])
    through = (EdgeId(1, 2, 0), EdgeId(2, 3, 0))
    assert validate_path(town, CAR, through)
    assert validate_path(town, CAR, (EdgeId(1, 2, 0), EdgeId(2, 5, 0))) == []
    bus = FeasibilityPolicy(VehicleProfile("bus"))
    assert validate_path(town, bus, through) == []


def test_psv_exemption_applies_to_buses_only():
    rule = TurnRestriction("no", 12, 2, 23, "no_straight_on", frozenset({"psv"}))
    town = build_town(restrictions=[rule])
    path = (EdgeId(1, 2, 0), EdgeId(2, 3, 0))
    assert validate_path(town, FeasibilityPolicy(VehicleProfile("bus")), path) == []
    assert validate_path(town, CAR, path)


def test_u_turn_only_at_dead_end(town):
    assert validate_path(town, CAR, (EdgeId(2, 3, 0), EdgeId(3, 2, 0)))
    assert validate_path(town, CAR, (EdgeId(3, 7, 0), EdgeId(7, 3, 0))) == []


def test_disconnected_component_gives_no_route(town):
    result = route(town, midpoint(1, 2), midpoint(8, 9))
    assert result.status == "no_route" and result.edges == ()


def test_snaps_past_an_island_to_a_connected_road():
    town = build_town()
    # Nearer to the island (8-9) than to the main road, both within range.
    point = Coordinate(28.0, 77.0455)
    result = route(town, midpoint(1, 2), point, max_snap_m=2000)
    assert result.status == "ok"
    assert "farther road" in " ".join(result.warnings)


def test_snap_failures(town):
    far = Coordinate(29.0, 78.0)
    assert route(town, far, midpoint(1, 2)).status == "origin_snap_failed"
    assert route(town, midpoint(1, 2), far).status == "destination_snap_failed"
    with pytest.raises(ValueError):
        route(town, Coordinate(100, 0), far)


def test_validate_path_reports_disconnection(town):
    assert validate_path(town, CAR, (EdgeId(1, 2, 0), EdgeId(5, 6, 0)))
