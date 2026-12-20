import unittest
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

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
from pathfinding.travel_time import FreeFlowTravelTime, VisibilityTravelTime, check_fifo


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


def visibility_travel(provider, spacing_m=1_000, slot_s=900.0):
    """Free flow slowed by ``provider``'s visibility on a fine lattice, by the
    step table: these tests are about integrating speeds that change."""
    field = PredictionExposureEvaluator(provider, cell_deg=0.005, slot_s=slot_s, block_cells=1, block_slots=1)
    return VisibilityTravelTime(FreeFlowTravelTime(), field, VisibilitySpeedModel(), spacing_m=spacing_m)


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
        duration = visibility_travel(provider, 500).traversal_seconds(self.edge, self.when)
        self.assertGreater(len({(q.lat, q.lon) for q in provider.queries}), 2)
        self.assertGreater(duration, self.edge.length_m / (80 * .85 / 3.6))

    def test_missing_visibility_is_explicit_and_nonzero(self):
        travel = visibility_travel(SpatialProvider(None))
        duration = travel.traversal_seconds(self.edge, self.when)
        self.assertAlmostEqual(duration, FreeFlowTravelTime().traversal_seconds(self.edge, self.when))
        self.assertGreater(travel.unknown_lookups, 0)

    def test_speed_model_is_monotonic_and_bounded(self):
        model = VisibilitySpeedModel()
        factors = [model.factor(v) for v in (0, 100, 500, 1_000, 10_000)]
        self.assertEqual(factors, sorted(factors))
        self.assertGreater(min(factors), 0)
        self.assertEqual(max(factors), 1)
        self.assertIsNone(model.factor(None))
        with self.assertRaises(ValueError):
            VisibilitySpeedModel([(200, 0.9), (float("inf"), 0.5)])

    def test_fifo_holds_when_the_forecast_improves(self):
        # The case that made the sampled model overtake itself: 50 km of road,
        # 100 m visibility that jumps to 10 km on the half hour.
        long_edge = RoadEdge(EdgeId(1, 2, 0), 50_000, self.edge.geometry, "primary", tags={"maxspeed": "80"})
        travel = visibility_travel(ClearingProvider(), 10_000)
        self.assertIsNone(check_fifo(travel, long_edge, self.when, self.when + timedelta(hours=3), timedelta(seconds=37)))
        free = FreeFlowTravelTime().traversal_seconds(long_edge, self.when)
        self.assertGreater(travel.traversal_seconds(long_edge, self.when), free)
        self.assertGreaterEqual(travel.max_speed_mps, 80 * .85 / 3.6)

    def test_parts_of_an_edge_add_up_to_the_whole(self):
        travel = visibility_travel(ClearingProvider(), 500)
        entry = self.when + timedelta(minutes=29)
        whole = travel.traversal_seconds(self.edge, entry)
        first = travel.seconds_between(self.edge, entry, 0.0, 0.4)
        second = travel.seconds_between(self.edge, entry + timedelta(seconds=first), 0.4, 1.0)
        self.assertAlmostEqual(first + second, whole, places=4)
        self.assertGreater(first, 0)

    def test_only_one_canonical_algorithm_is_exposed(self):
        self.assertEqual(ALGORITHM_REGISTRY.supported, ("time_dependent_astar",))
        self.assertEqual(ALGORITHM_REGISTRY.resolve("astar").name, "time_dependent_astar")
        with self.assertRaises(ValueError):
            ALGORITHM_REGISTRY.resolve("dijkstra")

    def test_insat_fixture_is_explicitly_provenanced(self):
        fixture = InsatJsonFixture.load(Path(__file__).parent.parent / "data_pipeline/satellite/fixtures/insat_fog_fixture.json")
        sample = fixture.sample(28.6139, 77.2090, self.when)
        self.assertEqual(sample["fog_flag"], 1)
        self.assertTrue(sample["provenance"]["fixture"])
        self.assertEqual(sample["source"], "INSAT-fixture")
        self.assertIs(sample["synthetic"], True)
        self.assertEqual(sample["data_type"], "SYNTHETIC")
        far = fixture.sample(10.0, 70.0, self.when)
        self.assertEqual((far["quality"], far["synthetic"]), ("MISSING", True))

    def test_a_sample_hdf_product_is_marked_synthetic(self):
        h5py = pytest.importorskip("h5py")
        import numpy as np
        with tempfile.TemporaryDirectory() as directory:
            def product(name, **attributes):
                path = Path(directory) / name
                with h5py.File(path, "w") as handle:
                    handle.attrs.update(attributes)
                    for key, value in (("Latitude", 28.6), ("Longitude", 77.2), ("FOG", 1)):
                        handle.create_dataset(key, data=np.array([[value]], dtype="f4"))
                return InsatHdfProduct(path, latitude_path="Latitude", longitude_path="Longitude", fog_path="FOG",
                                       fog_positive_values=[1], valid_time="2026-12-19T00:00:00Z")
            real = product("3DIMG_19DEC2026_0800_L2C_FOG.h5", Product_Type="L2C FOG")
            self.assertFalse(real.synthetic or real.sample(28.6, 77.2).synthetic)
            for made_up in (product("sample_fog.h5"), product("3DIMG.h5", Source="Synthetic scene")):
                self.assertTrue(made_up.synthetic and made_up.sample(28.6, 77.2).synthetic)

    def test_insat_hdf_reader_applies_metadata_and_explicit_fog_codes(self):
        h5py = pytest.importorskip("h5py")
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

    def test_insat_hdf_reader_handles_1d_dimension_scale_lat_lon(self):
        """MOSDAC's documented convention for 3DIMG_L2C_FOG/3RIMG_L2C_FOG
        (and other map-projected L2 products): Latitude/Longitude are 1-D
        HDF5 dimension scales over a regular grid, not a per-pixel 2-D
        array matching the data's own shape. Confirmed via the official
        product documentation (mosdac.gov.in/docs/INSAT3D_Products.pdf),
        not assumed -- see Priority 3 of the Phase 2 checkpoint."""
        h5py = pytest.importorskip("h5py")
        import numpy as np
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "3DIMG_19DEC2026_0800_L2C_FOG.h5"
            with h5py.File(path, "w") as handle:
                handle.attrs["Product_Type"] = "L2C FOG"
                # 1-D dimension scales: 3 latitude rows x 4 longitude columns,
                # deliberately different lengths so the old shape-equality
                # check (which this replaces) would have raised instead of
                # reading this file at all.
                handle.create_dataset("Latitude", data=np.array([29.0, 28.5, 28.0], dtype="f4"))
                handle.create_dataset("Longitude", data=np.array([76.5, 77.0, 77.5, 78.0], dtype="f4"))
                fog = handle.create_dataset("FOG", data=np.array([
                    [0, 0, 0, 0],
                    [0, 1, 1, 0],   # the fogged cell sits at row 1 (lat 28.5), col 1-2 (lon 77.0-77.5)
                    [0, 0, 0, 0],
                ], dtype="i2"))
            product = InsatHdfProduct(path, latitude_path="Latitude", longitude_path="Longitude",
                                      fog_path="FOG", fog_positive_values=[1], fog_negative_values=[0])
            foggy = product.sample(28.5, 77.1)   # nearest to row 1 (lat 28.5), col 1 (lon 77.0)
            self.assertEqual(foggy.fog_flag, 1)
            self.assertEqual(foggy.quality, "OK")
            clear = product.sample(29.0, 76.5)   # nearest to row 0, col 0
            self.assertEqual(clear.fog_flag, 0)
            far = product.sample(5.0, 5.0)       # nowhere near the grid at all
            self.assertEqual(far.quality, "MISSING")

    def test_reproducible_road_route_fixture(self):
        nodes = [RoadNode(1, 28.60, 77.20), RoadNode(2, 28.61, 77.21)]
        graph = RoadGraph(nodes, [self.edge])
        exposure = PredictionExposureEvaluator(
            MockFogProvider([], self.when, timedelta(hours=2)),
            cell_deg=0.01, block_cells=1, block_slots=1,
        )
        travel = visibility_travel(FixtureExposureProvider(), 500)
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
