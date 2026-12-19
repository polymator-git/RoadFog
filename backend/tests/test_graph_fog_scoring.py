import asyncio
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from services.graph_fog_scoring import (
    ScoringConfig,
    edge_cost,
    risk_category,
    sample_edge_points,
    score_road_graph,
    score_weather_record,
    score_route,
    validate_graph,
)
from services import weather_api


def weather_provider(points, start, end):
    records = []
    for point in points:
        records.append({
            "latitude": point["lat"],
            "longitude": point["lon"],
            "valid_time": start.isoformat().replace("+00:00", "Z"),
            "source": "mock",
            "temperature_c": 10.0,
            "dewpoint_c": 9.5,
            "humidity_percent": 95.0,
            "wind_speed_kmh": 3.0,
            "cloud_cover_percent": 20.0,
            "visibility_m": 800.0,
        })
    return records


class GraphFogScoringTests(unittest.TestCase):
    def test_forecast_provider_batches_coordinates_and_caches(self):
        answers = [
            {"latitude": 28.6, "longitude": 77.2, "hourly": {
                "time": ["2026-12-19T12:00", "2026-12-19T13:00"],
                "temperature_2m": [10, 11], "relative_humidity_2m": [90, 91],
                "dew_point_2m": [9, 10], "wind_speed_10m": [3, 4],
                "wind_direction_10m": [180, 181], "cloud_cover": [20, 21],
                "visibility": [800, 900], "precipitation": [0, 0],
                "surface_pressure": [1000, 1001],
            }},
            {"latitude": 28.7, "longitude": 77.3, "hourly": {
                "time": ["2026-12-19T12:00", "2026-12-19T13:00"],
                "temperature_2m": [10, 11], "relative_humidity_2m": [90, 91],
                "dew_point_2m": [9, 10], "wind_speed_10m": [3, 4],
                "wind_direction_10m": [180, 181], "cloud_cover": [20, 21],
                "visibility": [800, 900], "precipitation": [0, 0],
                "surface_pressure": [1000, 1001],
            }},
        ]

        class Client:
            calls = 0

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, params):
                self.calls += 1
                self.params = params
                return httpx.Response(200, json=answers, request=httpx.Request("GET", url))

        client = Client()
        start = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
        with patch.object(weather_api.httpx, "AsyncClient", return_value=client):
            records = asyncio.run(weather_api.fetch_forecast_for_coordinates(
                [{"lat": 28.6, "lon": 77.2}, {"lat": 28.7, "lon": 77.3}], start, start
            ))
            second = asyncio.run(weather_api.fetch_forecast_for_coordinates(
                [{"lat": 28.6, "lon": 77.2}, {"lat": 28.7, "lon": 77.3}], start, start
            ))
        self.assertEqual(client.calls, 1)
        self.assertEqual(len(records), 4)
        self.assertEqual(len(second), 4)
        self.assertEqual(client.params["latitude"], "28.6,28.7")

    def test_graph_validation_preserves_ids_and_calculates_missing_length(self):
        graph = {
            "nodes": [
                {"node_id": "A", "lat": 28.6, "lon": 77.2},
                {"node_id": "B", "lat": 28.7, "lon": 77.3},
            ],
            "edges": [{"edge_id": "AB", "source": "A", "target": "B"}],
        }
        nodes, edges = validate_graph(graph)
        self.assertEqual([node["node_id"] for node in nodes], ["A", "B"])
        self.assertEqual(edges[0]["edge_id"], "AB")

    def test_disconnected_components_are_accepted_and_bad_references_rejected(self):
        graph = {
            "nodes": [
                {"node_id": "A", "lat": 28.6, "lon": 77.2},
                {"node_id": "B", "lat": 28.7, "lon": 77.3},
                {"node_id": "C", "lat": 29.7, "lon": 76.3},
            ],
            "edges": [{"edge_id": "AB", "source": "A", "target": "B"}],
        }
        nodes, edges = validate_graph(graph)
        self.assertEqual(len(nodes), 3)
        self.assertEqual(len(edges), 1)
        graph["edges"].append({"edge_id": "bad", "source": "B", "target": "missing"})
        with self.assertRaisesRegex(ValueError, "unknown node"):
            validate_graph(graph)

    def test_long_edge_has_configurable_intermediate_samples(self):
        points = sample_edge_points(
            {"lat": 28.6, "lon": 77.2},
            {"lat": 28.7, "lon": 77.3},
            5_000,
            1_000,
        )
        self.assertEqual(len(points), 6)
        self.assertEqual(points[0]["distance_from_start_m"], 0)
        self.assertEqual(points[-1]["distance_from_start_m"], 5_000)

    def test_missing_required_features_are_explicit(self):
        result = score_weather_record({"source": "mock"})
        self.assertEqual(result["status"], "UNAVAILABLE")
        self.assertIsNone(result["combined_road_risk_score"])
        self.assertEqual(result["risk_category"], "UNAVAILABLE")

    def test_risk_categories_and_nonnegative_cost(self):
        self.assertEqual(risk_category(10), "LOW")
        self.assertEqual(risk_category(85), "VERY_HIGH")
        self.assertAlmostEqual(edge_cost({"length_m": 1000, "combined_edge_risk_score": 80}, "fog_averse"), 3400)

    def test_uneven_directed_graph_scores_nodes_and_edges(self):
        graph = {
            "nodes": [
                {"node_id": "origin", "lat": 28.6000, "lon": 77.2000},
                {"node_id": "mid", "lat": 28.6500, "lon": 77.2500},
                {"node_id": "destination", "lat": 28.8000, "lon": 77.3500},
            ],
            "edges": [
                {"edge_id": "short", "source": "origin", "target": "mid", "length_m": 500},
                {"edge_id": "long", "source": "mid", "target": "destination", "length_m": 5_000, "speed_kmh": 50},
            ],
        }
        result = asyncio.run(score_road_graph(
            graph,
            datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
            weather_provider=weather_provider,
        ))
        self.assertEqual([node["node_id"] for node in result["nodes"]], ["origin", "mid", "destination"])
        self.assertEqual([edge["edge_id"] for edge in result["edges"]], ["short", "long"])
        self.assertEqual(result["edges"][0]["sample_count"], 2)
        self.assertGreater(result["edges"][1]["sample_count"], 2)
        self.assertIsNotNone(result["edges"][1]["combined_edge_risk_score"])
        self.assertGreater(result["edges"][1]["estimated_travel_time_s"], 0)

    def test_ordered_route_accumulates_arrival_times(self):
        result = asyncio.run(score_route(
            {"coordinates": [[77.2, 28.6], [77.3, 28.7], [77.4, 28.8]], "travel_time_s": [600, 1200]},
            datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc),
            weather_provider=weather_provider,
        ))
        self.assertEqual(result["nodes"][1]["arrival_time"], "2026-12-19T12:10:00Z")
        self.assertEqual(result["nodes"][2]["arrival_time"], "2026-12-19T12:30:00Z")
        self.assertEqual(result["edges"][1]["entry_time"], "2026-12-19T12:10:00Z")
        self.assertEqual(result["edges"][1]["exit_time"], "2026-12-19T12:30:00Z")


class SatelliteWeatherBlendTests(unittest.TestCase):
    """Priority 3/4 of the Phase 2 checkpoint: how satellite observations
    interact with weather, including when they disagree -- previously
    untested (satellite_fog_weight existed in services/graph_fog_scoring.py
    but no test exercised it)."""

    CLEAR_WEATHER = {
        "temperature_c": 22.0, "dewpoint_c": 8.0, "humidity_percent": 40.0,
        "wind_speed_kmh": 20.0, "cloud_cover_percent": 5.0, "visibility_m": 10000.0,
    }

    def test_no_satellite_signal_is_unaffected(self):
        result = score_weather_record(dict(self.CLEAR_WEATHER))
        self.assertEqual(result["status"], "OK")
        self.assertNotIn("satellite", result["data_sources"])

    def test_satellite_is_disabled_by_default_even_when_a_flag_is_present(self):
        """Phase 2 deferral: no real MOSDAC file has ever validated the INSAT
        adapter, so satellite_fog_weight now defaults to 0.0 -- a satellite
        flag present in the record must be a complete no-op unless a caller
        explicitly opts in via ScoringConfig/scoring_config."""
        self.assertEqual(ScoringConfig().satellite_fog_weight, 0.0)
        without = score_weather_record(dict(self.CLEAR_WEATHER))["combined_road_risk_score"]
        with_flag = score_weather_record({**self.CLEAR_WEATHER, "satellite_fog_indicator": 1})[
            "combined_road_risk_score"]
        self.assertEqual(without, with_flag)

    def test_satellite_agreeing_with_clear_weather_stays_low(self):
        """Exercises the blend mechanism itself via an explicit opt-in config
        (satellite_fog_weight=0.2, the old default) -- the mechanism is kept
        and tested even though it is off by default now."""
        config = ScoringConfig(satellite_fog_weight=0.2)
        record = {**self.CLEAR_WEATHER, "satellite_fog_indicator": 0}
        clear = score_weather_record(dict(self.CLEAR_WEATHER), config)["combined_road_risk_score"]
        agreeing = score_weather_record(record, config)["combined_road_risk_score"]
        self.assertLessEqual(agreeing, clear + 1e-6)  # satellite confirming "no fog" cannot raise risk

    def test_satellite_disagreement_fog_flagged_over_clear_weather_raises_risk(self):
        """The satellite/weather disagreement scenario explicitly required by
        Priority 4, under an explicit opt-in config: weather alone reads as
        clear, but the satellite flags fog. The blend must move risk upward,
        not ignore or average away the disagreement silently."""
        config = ScoringConfig(satellite_fog_weight=0.2)
        clear_only = score_weather_record(dict(self.CLEAR_WEATHER), config)
        disagreeing = score_weather_record({**self.CLEAR_WEATHER, "satellite_fog_indicator": 1}, config)
        self.assertGreater(disagreeing["combined_road_risk_score"], clear_only["combined_road_risk_score"])
        # the satellite cannot swamp the weather-only score entirely on its
        # own at weight 0.2, by design (ScoringConfig).
        self.assertLess(disagreeing["combined_road_risk_score"], 100.0)

    def test_satellite_disagreement_clear_flagged_over_foggy_weather_lowers_risk(self):
        config = ScoringConfig(satellite_fog_weight=0.2)
        foggy_weather = {**self.CLEAR_WEATHER, "humidity_percent": 98.0, "wind_speed_kmh": 1.0,
                         "cloud_cover_percent": 95.0, "visibility_m": 150.0}
        weather_only = score_weather_record(dict(foggy_weather), config)
        disagreeing = score_weather_record({**foggy_weather, "satellite_fog_indicator": 0}, config)
        self.assertLess(disagreeing["combined_road_risk_score"], weather_only["combined_road_risk_score"])

    def test_satellite_weight_of_zero_makes_the_flag_a_no_op(self):
        config = ScoringConfig(satellite_fog_weight=0.0)
        without = score_weather_record(dict(self.CLEAR_WEATHER), config)["combined_road_risk_score"]
        with_flag = score_weather_record({**self.CLEAR_WEATHER, "satellite_fog_indicator": 1}, config)[
            "combined_road_risk_score"]
        self.assertEqual(without, with_flag)

    def test_satellite_provider_requires_explicit_enable_flag(self):
        """A leftover FOGROUTE_INSAT_FIXTURE/HDF path alone must not silently
        activate the experimental satellite provider -- FOGROUTE_ENABLE_SATELLITE
        must also be set. Defense in depth alongside satellite_fog_weight=0.0."""
        from pathfinding.environment import satellite_from_env
        fixture_path = str(Path(__file__).resolve().parents[1]
                           / "data_pipeline/satellite/fixtures/insat_fog_fixture.json")
        disabled = {"FOGROUTE_INSAT_FIXTURE": fixture_path}
        self.assertIsNone(satellite_from_env(disabled))
        enabled = {**disabled, "FOGROUTE_ENABLE_SATELLITE": "1"}
        self.assertIsNotNone(satellite_from_env(enabled))

    def test_invalid_satellite_weight_is_rejected(self):
        # ScoringConfig itself is a plain frozen dataclass with no
        # __post_init__; validation lives in from_mapping (the API-facing
        # constructor), not the dataclass constructor directly.
        with self.assertRaises(ValueError):
            ScoringConfig.from_mapping({"satellite_fog_weight": 1.5})


if __name__ == "__main__":
    unittest.main()
