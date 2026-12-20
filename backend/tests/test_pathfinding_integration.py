import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from pathfinding.forecast import FogPrediction, PredictionQuery
from pathfinding.environment import OpenMeteoPredictionProvider
from pathfinding.prediction import PredictionExposureEvaluator
from pathfinding.speed import VisibilitySpeedModel
from pathfinding.travel_time import FreeFlowTravelTime, VisibilityTravelTime
from pathfinding.schemas import Coordinate, EdgeId, RoadEdge, RoadNode
from main import app


class FakeProvider:
    def __init__(self, visibility_m=500):
        self.visibility_m = visibility_m

    def predict_batch(self, queries):
        return [FogPrediction(q.time, "test", risk_score=80, visibility_m=self.visibility_m) for q in queries]


class PathfindingIntegrationTests(unittest.TestCase):
    def test_visibility_reduces_effective_speed(self):
        edge = RoadEdge(EdgeId(1, 2, 0), 1_000, (Coordinate(28.6, 77.2), Coordinate(28.61, 77.21)), "primary", tags={"maxspeed": "80"})
        free = FreeFlowTravelTime()
        model = VisibilityTravelTime(free, PredictionExposureEvaluator(FakeProvider(500)), VisibilitySpeedModel())
        when = datetime(2026, 12, 19, tzinfo=timezone.utc)
        self.assertAlmostEqual(model.traversal_seconds(edge, when), free.traversal_seconds(edge, when) / 0.55)

    def test_prediction_contract_keeps_heuristic_risk_distinct(self):
        prediction = FakeProvider().predict_batch([PredictionQuery(28.6, 77.2, datetime(2026, 12, 19, tzinfo=timezone.utc))])[0]
        self.assertIsNone(prediction.probability)
        self.assertEqual(prediction.risk_score, 80)

    def test_routing_api_is_mounted(self):
        paths = set(app.openapi()["paths"])
        self.assertIn("/api/v1/optimize-route", paths)
        self.assertIn("/api/v1/navigation/start", paths)

    def test_navigation_session_polling_has_hysteresis(self):
        from fastapi.testclient import TestClient
        client = TestClient(app)
        route = {
            "origin": {"lat": 28.6139, "lon": 77.2090},
            "destination": {"lat": 28.6149, "lon": 77.2100},
            "departure_time": "2026-12-19T08:00:00Z",
            "exposure": {"model": "synthetic"},
            "options": {"time_budget_s": 1, "alternatives": 0},
        }
        with patch("pathfinding.api.optimize", return_value={"status": "ok", "routes": []}):
            started = client.post("/api/v1/navigation/start", json={"route": route, "simulated": True})
            self.assertEqual(started.status_code, 200)
            session_id = started.json()["session_id"]
            update = client.post(f"/api/v1/navigation/{session_id}/location", json={
                "lat": 28.6139, "lon": 77.2090,
                "timestamp": (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat(),
            })
            self.assertEqual(update.status_code, 200)
            self.assertFalse(update.json()["rerouted"])
            self.assertEqual(client.delete(f"/api/v1/navigation/{session_id}").status_code, 200)

    def test_open_meteo_adapter_preserves_visibility_and_uses_risk(self):
        record = {
            "latitude": 28.6, "longitude": 77.2,
            "valid_time": "2026-12-19T00:00:00Z", "source": "Open-Meteo",
            "temperature_c": 10, "dewpoint_c": 9, "humidity_percent": 95,
            "wind_speed_kmh": 3, "cloud_cover_percent": 90,
            "visibility_m": 600,
        }
        with patch("pathfinding.environment.fetch_forecast_for_coordinates", return_value=[record]):
            result = OpenMeteoPredictionProvider().predict_batch([
                PredictionQuery(28.6, 77.2, datetime(2026, 12, 19, tzinfo=timezone.utc))
            ])[0]
        self.assertEqual(result.visibility_m, 600)
        self.assertIsNone(result.probability)
        self.assertIsNotNone(result.risk_score)

    def test_open_meteo_prefetch_is_one_grid_batch_and_reuses_cache(self):
        provider = OpenMeteoPredictionProvider(cell_deg=0.05)
        record = {
            "latitude": 28.6, "longitude": 77.2,
            "valid_time": "2026-12-19T08:00:00Z", "source": "Open-Meteo",
            "temperature_c": 10, "dewpoint_c": 9, "humidity_percent": 95,
            "wind_speed_kmh": 3, "wind_direction_degrees": 180,
            "cloud_cover_percent": 90, "visibility_m": 600,
        }
        with patch("pathfinding.environment.fetch_forecast_for_coordinates", return_value=[record]) as fetch:
            provider.prefetch([Coordinate(28.6, 77.2)], datetime(2026, 12, 19, 8, tzinfo=timezone.utc),
                              datetime(2026, 12, 19, 9, tzinfo=timezone.utc))
            provider.predict_batch([PredictionQuery(28.6, 77.2, datetime(2026, 12, 19, 8, tzinfo=timezone.utc))])
        self.assertEqual(fetch.call_count, 1)
        self.assertGreaterEqual(provider.stats["cache_hits"], 1)
        self.assertEqual(provider.stats["fetch_calls"], 1)


if __name__ == "__main__":
    unittest.main()
