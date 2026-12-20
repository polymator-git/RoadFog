"""Refusals say which trip end is the problem, and whether it is abroad or only off the road map."""
from types import SimpleNamespace

from pathfinding.api import _coverage_http
from pathfinding.corridor import CoverageError
from pathfinding.country import in_india
from pathfinding.regions import RegionRegistry, load_regions
from pathfinding.schemas import Coordinate

DELHI, AGRA, JAIPUR = Coordinate(28.6139, 77.209), Coordinate(27.1767, 78.0081), Coordinate(26.9124, 75.7873)
KATHMANDU, LAHORE = Coordinate(27.7172, 85.324), Coordinate(31.5204, 74.3587)


def northern_only():
    """Stands in for the northern-zone store: Delhi and Jaipur, not Agra."""
    return SimpleNamespace(region="india-northern", covers=lambda p: p in (DELHI, JAIPUR))


def refusal(tmp_path, origin, destination, providers=None) -> CoverageError:
    registry = RegionRegistry(load_regions(), root=tmp_path)
    providers = [northern_only()] if providers is None else providers
    return registry._coverage_error(providers, {"origin": origin, "destination": destination})


def test_the_boundary_knows_india_from_its_neighbours():
    for place in (DELHI, AGRA, JAIPUR, Coordinate(34.1526, 77.5771), Coordinate(11.6683, 92.7378)):
        assert in_india(place), place
    for place in (KATHMANDU, LAHORE, Coordinate(23.8103, 90.4125), Coordinate(6.9271, 79.8612)):
        assert not in_india(place), place


def test_a_town_in_india_beyond_the_road_map_is_not_called_abroad(tmp_path):
    error = refusal(tmp_path, DELHI, AGRA)
    assert error.code == "outside_coverage"
    assert error.points == {"origin": {"in_india": True, "covered": True},
                            "destination": {"in_india": True, "covered": False}}
    assert "in India but outside the road map" in str(error)
    assert "Northern Zone" in str(error)


def test_a_place_abroad_is_called_abroad(tmp_path):
    error = refusal(tmp_path, DELHI, KATHMANDU)
    assert error.code == "outside_india"
    assert error.points["destination"]["in_india"] is False
    assert str(error).startswith("The destination is outside India")
    both = refusal(tmp_path, LAHORE, KATHMANDU)
    assert str(both).startswith("The origin and destination are outside India")


def test_two_places_on_different_maps_are_explained(tmp_path):
    other = SimpleNamespace(region="india", covers=lambda p: p == AGRA)
    error = refusal(tmp_path, DELHI, AGRA, [northern_only(), other])
    assert error.code == "outside_coverage"
    assert all(f["covered"] for f in error.points.values())
    assert "different road maps" in str(error)


def test_no_road_map_installed(tmp_path):
    assert "no road map installed" in str(refusal(tmp_path, DELHI, JAIPUR, []))


def test_the_api_passes_the_details_on():
    error = CoverageError("The destination is outside India.", code="outside_india",
                          points={"destination": {"in_india": False, "covered": False}}, regions=["India"])
    http = _coverage_http(error)
    assert http.status_code == 422
    assert http.detail == {"code": "outside_india", "message": "The destination is outside India.",
                           "points": {"destination": {"in_india": False, "covered": False}}, "coverage": ["India"]}
    # A provider's own refusal (no details) keeps the old shape.
    assert _coverage_http(CoverageError("x is outside region y")).detail == {
        "code": "outside_coverage", "message": "x is outside region y"}
