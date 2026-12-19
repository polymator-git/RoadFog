import unittest
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

from data_pipeline.satellite.insat import InsatHdfProduct, InsatJsonFixture, inspect_hdf_product
from pathfinding.algorithms import ALGORITHM_REGISTRY
from pathfinding.forecast import FogPrediction
from pathfinding.prediction import MockFogProvider, PredictionExposureEvaluator
from pathfinding.graph import RoadGraph
from pathfinding.schemas import RoadNode
from pathfinding.feasibility import FeasibilityPolicy
from pathfinding.search.time_dependent import time_dependent_route
from pathfinding.costs import ObjectiveWeights, ReferenceScales
from pathfinding.geo import Coordinate
from pathfinding.schemas import EdgeId, RoadEdge
from pathfinding.speed import VisibilitySpeedModel
from pathfinding.travel_time import FifoEnvelopeTravelTime, FreeFlowTravelTime, SampledVisibilityTravelTime, check_fifo


class SpatialProvider:
    def __init__(self, visibility=500):
        self.visibility = visibility
        self.queries = []

    def predict_batch(self, queries):
        self.queries.extend(queries)
        return [FogPrediction(q.time, "fixture", visibility_m=self.visibility, risk_score=80) for q in queries]


class ClearingProvider(SpatialProvider):
    def predict_batch(self, queries):
        return [FogPrediction(q.time, "fixture", visibility_m=(100 if q.time.minute < 30 else 10_000), risk_score=80) for q in queries]


class FixtureExposureProvider:
    def predict_batch(self, queries):
        return [FogPrediction(q.time, "fixture", visibility_m=500, risk_score=80) for q in queries]


class SatelliteAndTimeDependentTests(unittest.TestCase):
    def setUp(self):
        self.edge = RoadEdge(
            EdgeId(1, 2, 0), 3_000,
            (Coordinate(28.60, 77.20), Coordinate(28.61, 77.21), Coordinate(28.62, 77.22)),
            "primary", tags={"maxspeed": "80"},
        )
        self.when = datetime(2026, 12, 19, tzinfo=timezone.utc)

    def test_long_edge_uses_multiple_visibility_samples(self):
        provider = SpatialProvider(500)
        travel = SampledVisibilityTravelTime(provider, max_sample_spacing_m=500)
        duration = travel.traversal_seconds(self.edge, self.when)
        self.assertGreater(len(provider.queries), 2)
        self.assertGreater(duration, self.edge.length_m / (80 * .85 / 3.6))
        self.assertLessEqual(travel.last_result.min_speed_kph, 80 * .85)

    def test_missing_visibility_is_explicit_and_nonzero(self):
        provider = SpatialProvider(None)
        travel = SampledVisibilityTravelTime(provider, max_sample_spacing_m=1_000)
        duration = travel.traversal_seconds(self.edge, self.when)
        self.assertGreater(duration, 0)
        self.assertEqual(travel.last_result.unknown_samples, travel.last_result.sample_count - 1)

    def test_speed_model_is_monotonic_and_bounded(self):
        model = VisibilitySpeedModel()
        speeds = [model.effective_speed_kph(80, v)[0] for v in (100, 500, 1_000, 10_000)]
        self.assertEqual(speeds, sorted(speeds))
        self.assertGreaterEqual(min(speeds), 1)

    def test_fifo_check_passes_for_static_visibility_and_upper_bound_is_base(self):
        travel = SampledVisibilityTravelTime(SpatialProvider(500), max_sample_spacing_m=1_000)
        violation = check_fifo(travel, self.edge, self.when, self.when + timedelta(hours=1), timedelta(minutes=10))
        self.assertIsNone(violation)
        self.assertGreaterEqual(travel.max_speed_mps, 80 * .85 / 3.6)

    def test_fifo_check_reports_when_forecast_improvement_can_break_fifo(self):
        long_edge = RoadEdge(EdgeId(1, 2, 0), 50_000, self.edge.geometry, "primary", tags={"maxspeed": "80"})
        travel = SampledVisibilityTravelTime(ClearingProvider(), max_sample_spacing_m=10_000)
        violation = check_fifo(travel, long_edge, self.when, self.when + timedelta(hours=1), timedelta(minutes=10))
        self.assertIsNotNone(violation)

    def test_fifo_envelope_removes_sampled_later_departure_violation(self):
        long_edge = RoadEdge(EdgeId(1, 2, 0), 50_000, self.edge.geometry, "primary", tags={"maxspeed": "80"})
        raw = SampledVisibilityTravelTime(ClearingProvider(), max_sample_spacing_m=10_000)
        fifo = FifoEnvelopeTravelTime(raw, grid_s=600, horizon_s=2 * 3600)
        previous = None
        for minutes in range(0, 61, 10):
            entry = self.when + timedelta(minutes=minutes)
            arrival = entry + timedelta(seconds=fifo.traversal_seconds(long_edge, entry))
            if previous is not None:
                self.assertGreaterEqual(arrival, previous)
            previous = arrival

    def test_fifo_envelope_interpolates_partial_edges_and_reuses_cache(self):
        raw = SampledVisibilityTravelTime(ClearingProvider(), max_sample_spacing_m=10_000)
        fifo = FifoEnvelopeTravelTime(raw, grid_s=600, horizon_s=2 * 3600)
        entry = self.when + timedelta(minutes=13)
        first = fifo.traversal_seconds(self.edge, entry, 0.4)
        cache_size = len(fifo._cache)
        second = fifo.traversal_seconds(self.edge, entry + timedelta(minutes=7), 0.4)
        self.assertGreater(first, 0)
        self.assertGreater(second, 0)
        self.assertEqual(cache_size, len(fifo._cache))

    def test_fifo_envelope_rejects_times_outside_fixed_domain(self):
        raw = SampledVisibilityTravelTime(SpatialProvider(500), max_sample_spacing_m=1_000)
        fifo = FifoEnvelopeTravelTime(raw, grid_s=600, horizon_s=3600)
        fifo.traversal_seconds(self.edge, self.when)
        with self.assertRaises(ValueError):
            fifo.traversal_seconds(self.edge, self.when + timedelta(hours=3))

    def test_fifo_envelope_is_monotone_between_grid_points_and_at_boundary(self):
        raw = SampledVisibilityTravelTime(ClearingProvider(), max_sample_spacing_m=10_000)
        fifo = FifoEnvelopeTravelTime(raw, grid_s=600, horizon_s=2 * 3600)
        arrivals = []
        for seconds in range(0, 2 * 3600 + 1, 37):
            entry = self.when + timedelta(seconds=seconds)
            arrivals.append(entry.timestamp() + fifo.traversal_seconds(self.edge, entry))
        self.assertTrue(all(a <= b + 1e-6 for a, b in zip(arrivals, arrivals[1:])))
        boundary = self.when + timedelta(hours=2)
        self.assertGreater(fifo.traversal_seconds(self.edge, boundary), 0)
        with self.assertRaises(ValueError):
            fifo.traversal_seconds(self.edge, boundary + timedelta(microseconds=1))

    def test_only_one_canonical_algorithm_is_exposed(self):
        self.assertEqual(ALGORITHM_REGISTRY.supported, ("time_dependent_astar",))
        self.assertEqual(ALGORITHM_REGISTRY.resolve("astar").name, "time_dependent_astar")
        with self.assertRaises(ValueError):
            ALGORITHM_REGISTRY.resolve("dijkstra")

    def test_insat_fixture_is_explicitly_provenanced(self):
        fixture = InsatJsonFixture.load(Path(__file__).parent / "data_pipeline/satellite/fixtures/insat_fog_fixture.json")
        sample = fixture.sample(28.6139, 77.2090, self.when)
        self.assertEqual(sample["fog_flag"], 1)
        self.assertTrue(sample["provenance"]["fixture"])
        self.assertEqual(sample["source"], "INSAT-fixture")

    def test_insat_hdf_reader_applies_metadata_and_explicit_fog_codes(self):
        import h5py
        import numpy as np
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "3DIMG_19DEC2026_0800_L2C_FOG.h5"
            with h5py.File(path, "w") as handle:
                handle.attrs["Product_Type"] = "L2C FOG"
                lat = handle.create_dataset("Latitude", data=np.array([[28.6, 28.7]], dtype="f4"))
                lon = handle.create_dataset("Longitude", data=np.array([[77.2, 77.3]], dtype="f4"))
                fog = handle.create_dataset("FOG", data=np.array([[1, 255]], dtype="i2"))
                fog.attrs["_FillValue"] = 255
                thermal = handle.create_dataset("TIR1", data=np.array([[2800, 2800]], dtype="i2"))
                thermal.attrs["scale_factor"] = 0.1
            description = inspect_hdf_product(path)
            self.assertIn("FOG", {item["path"] for item in description["datasets"]})
            product = InsatHdfProduct(path, latitude_path="Latitude", longitude_path="Longitude",
                                      fog_path="FOG", thermal_path="TIR1", fog_positive_values=[1],
                                      fog_negative_values=[0])
            sample = product.sample(28.6, 77.2)
            self.assertEqual(sample.fog_flag, 1)
            self.assertEqual(sample.fog_indicator, 1.0)
            self.assertAlmostEqual(sample.brightness_temperature_k, 280.0)
            self.assertEqual(sample.valid_time.hour, 8)

    def test_reproducible_road_route_fixture(self):
        nodes = [RoadNode(1, 28.60, 77.20), RoadNode(2, 28.61, 77.21)]
        graph = RoadGraph(nodes, [self.edge])
        exposure = PredictionExposureEvaluator(
            MockFogProvider([], self.when, timedelta(hours=2)),
            cell_deg=0.01, block_cells=1, block_slots=1,
        )
        travel = SampledVisibilityTravelTime(FixtureExposureProvider(), max_sample_spacing_m=500)
        result = time_dependent_route(
            graph, FeasibilityPolicy(), Coordinate(28.60, 77.20), Coordinate(28.61, 77.21),
            self.when, travel, exposure, ObjectiveWeights(time=1), ReferenceScales(1, 1, 1),
            max_snap_m=250, time_resolution_s=0, timeout_s=2,
        )
        self.assertEqual(result.path.status, "ok")
        self.assertFalse(result.stats.truncated)
        self.assertGreater(result.arrival, self.when)

    def test_fog_weight_can_choose_longer_clear_alternative(self):
        nodes = [RoadNode(1, 28.6000, 77.2000), RoadNode(2, 28.6050, 77.2050),
                 RoadNode(3, 28.6050, 77.1950), RoadNode(4, 28.6100, 77.2000)]
        edges = [
            RoadEdge(EdgeId(1, 2, 0), 1_000, (Coordinate(28.6000, 77.2000), Coordinate(28.6050, 77.2050)), "primary"),
            RoadEdge(EdgeId(2, 4, 0), 1_000, (Coordinate(28.6050, 77.2050), Coordinate(28.6100, 77.2000)), "primary"),
            RoadEdge(EdgeId(1, 3, 0), 1_500, (Coordinate(28.6000, 77.2000), Coordinate(28.6050, 77.1950)), "secondary"),
            RoadEdge(EdgeId(3, 4, 0), 1_500, (Coordinate(28.6050, 77.1950), Coordinate(28.6100, 77.2000)), "secondary"),
        ]
        graph = RoadGraph(nodes, edges)
        fog = MockFogProvider([(Coordinate(28.605, 77.205), 500, 1.0, None, None)], self.when)
        exposure = PredictionExposureEvaluator(fog, cell_deg=0.001, spacing_m=100)
        kwargs = dict(graph=graph, policy=FeasibilityPolicy(), origin=Coordinate(28.6000, 77.2000),
                      destination=Coordinate(28.6100, 77.2000), departure=self.when,
                      travel_time=FreeFlowTravelTime(), exposure=exposure, max_snap_m=100,
                      time_resolution_s=0, timeout_s=2)
        fastest = time_dependent_route(**kwargs, weights=ObjectiveWeights(time=1), scales=ReferenceScales(1, 1, 1))
        safer = time_dependent_route(**kwargs, weights=ObjectiveWeights(time=1, exposure=10), scales=ReferenceScales(1, 1, 1))
        self.assertEqual(fastest.path.edges, (EdgeId(1, 2, 0), EdgeId(2, 4, 0)))
        self.assertEqual(safer.path.edges, (EdgeId(1, 3, 0), EdgeId(3, 4, 0)))

    def test_fog_change_can_switch_remaining_route(self):
        centre = Coordinate(28.605, 77.205)
        issued = self.when
        graph = RoadGraph(
            [RoadNode(1, 28.6000, 77.2000), RoadNode(2, 28.6050, 77.2050),
             RoadNode(3, 28.6050, 77.1950), RoadNode(4, 28.6100, 77.2000)],
            [RoadEdge(EdgeId(1, 2, 0), 1_000, (Coordinate(28.6000, 77.2000), centre), "primary"),
             RoadEdge(EdgeId(2, 4, 0), 1_000, (centre, Coordinate(28.6100, 77.2000)), "primary"),
             RoadEdge(EdgeId(1, 3, 0), 1_500, (Coordinate(28.6000, 77.2000), Coordinate(28.6050, 77.1950)), "secondary"),
             RoadEdge(EdgeId(3, 4, 0), 1_500, (Coordinate(28.6050, 77.1950), Coordinate(28.6100, 77.2000)), "secondary")])
        def route(at, fog_start):
            provider = MockFogProvider([(centre, 500, 1.0, fog_start, None)], issued,
                                       lead=timedelta(hours=4))
            exposure = PredictionExposureEvaluator(provider, cell_deg=0.001, spacing_m=100)
            return time_dependent_route(graph, FeasibilityPolicy(), Coordinate(28.6000, 77.2000),
                                        Coordinate(28.6100, 77.2000), at, FreeFlowTravelTime(), exposure,
                                        ObjectiveWeights(time=1, exposure=10), ReferenceScales(1, 1, 1),
                                        max_snap_m=100, time_resolution_s=0, timeout_s=2).path.edges
        self.assertEqual(route(self.when, self.when + timedelta(hours=1)), (EdgeId(1, 2, 0), EdgeId(2, 4, 0)))
        self.assertEqual(route(self.when + timedelta(hours=1), self.when), (EdgeId(1, 3, 0), EdgeId(3, 4, 0)))


if __name__ == "__main__":
    unittest.main()
