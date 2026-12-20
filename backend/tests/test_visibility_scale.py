"""The one visibility scale: IMD bands and the fog-risk severity the router prices."""
import math

import pytest

from pathfinding.visibility import BANDS, band, describe, fog_probability_severity, severity


@pytest.mark.parametrize("metres, expected", [
    (20_000, "clear"), (1_000, "clear"), (999, "shallow"), (500, "shallow"), (499, "moderate"),
    (200, "moderate"), (199, "dense"), (50, "dense"), (49, "very_dense"), (0, "very_dense")])
def test_bands_follow_the_imd_categories(metres, expected):
    assert band(metres).id == expected


def test_unknown_visibility_is_never_clear():
    for value in (None, math.nan, -1.0, math.inf):
        assert severity(value) is None
    assert band(None) is None


def test_no_fog_costs_nothing_and_denser_fog_costs_more():
    assert severity(1_000) == 0 == severity(10_000)
    assert severity(500) == pytest.approx(0.25) and severity(200) == pytest.approx(1.0)
    assert severity(50) == pytest.approx(3.0) == severity(10)
    values = [severity(v) for v in (999, 800, 600, 400, 300, 150, 100, 60)]
    assert values == sorted(values) and len(set(values)) == len(values)  # strictly rising as visibility falls


def test_a_station_probability_is_a_chance_of_shallow_fog():
    assert fog_probability_severity(0) == 0
    assert fog_probability_severity(1) == pytest.approx(severity(700))
    assert fog_probability_severity(0.5) == pytest.approx(0.5 * severity(700))
    assert fog_probability_severity(None) is None


def test_the_scale_is_published_for_the_legend():
    scale = describe()
    assert [b["id"] for b in scale["bands"]] == [b.id for b in BANDS]
    assert scale["bands"][0] == {"id": "clear", "label": "Good visibility", "colour": BANDS[0].colour,
                                 "min_m": 1000.0, "max_m": None}
    assert scale["bands"][-1]["min_m"] is None and scale["bands"][-1]["max_m"] == 50.0


def test_station_probability_is_shown_as_likely_fog_never_as_a_density():
    from types import SimpleNamespace

    from pathfinding.api import _fog_probability, _prediction_band

    def station(p):
        return SimpleNamespace(visibility_m=None, coverage="model_prediction", risk_score=100 * p)

    assert [_prediction_band(station(p)) for p in (0.0, 0.49, 0.5, 0.99)] == ["clear", "clear", "shallow", "shallow"]
    assert _fog_probability(station(0.73)) == 0.73
    assert _prediction_band(SimpleNamespace(visibility_m=120.0, coverage="forecast", risk_score=None)) == "dense"
    assert _prediction_band(None) == "unknown"
