"""Lightweight INSAT HDF feature extraction.

EXPERIMENTAL, DEFERRED (Phase 2): this module's ingestion mechanics are real
and tested (real MOSDAC filename parsing, real HDF5 decoding, both the
documented 1-D dimension-scale and 2-D per-pixel grid conventions), but it
has never been run against a real downloaded product -- only synthetic
fixtures built by its own tests. Obtaining and validating a real
3DIMG_L2C_FOG/3RIMG_L2C_FOG file is an external blocker (MOSDAC account +
manual download). It does not affect the active production pipeline by
default: see ``pathfinding.environment.satellite_from_env`` (requires
``FOGROUTE_ENABLE_SATELLITE=1``) and
``services.graph_fog_scoring.ScoringConfig.satellite_fog_weight`` (defaults
to 0.0) -- both must be deliberately overridden for this module's output to
influence risk or routing at all. See docs/fog-prediction-interface.md's
"Satellite (INSAT/MOSDAC)" section for the full status and what real-data
validation would require.

MOSDAC products vary by product level and band names, so paths are explicit
configuration rather than guessed.  ``h5py`` is optional and is only needed
when processing a downloaded HDF5 product.
"""

from __future__ import annotations

import math
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence


@dataclass(frozen=True)
class SatelliteFeature:
    latitude: float
    longitude: float
    valid_time: datetime
    source: str
    data_type: str
    brightness_temperature_k: float | None = None
    brightness_temperature_difference_k: float | None = None
    fog_indicator: float | None = None
    fog_flag: int | None = None
    cloud_mask: int | None = None
    quality_flag: int | None = None
    quality: str = "UNKNOWN"
    provenance: dict | None = None
    synthetic: bool = False  # made-up or sample data, never an observation


def _utc(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise ValueError("satellite valid_time must be timezone-aware")
    return value.astimezone(timezone.utc)


def product_time_from_name(path: str | Path) -> datetime | None:
    """Parse the documented ``..._DDMMMYYYY_HHmm_...`` acquisition name."""
    match = re.search(r"_(\d{2}[A-Z]{3}\d{4})_(\d{4})_", Path(path).name.upper())
    if not match:
        return None
    return datetime.strptime(f"{match[1]} {match[2]}", "%d%b%Y %H%M").replace(tzinfo=timezone.utc)


def inspect_hdf_product(path: str | Path) -> dict:
    """Return dataset paths, shapes, dtypes and attributes without sampling."""
    try:
        import h5py
    except ImportError as error:
        raise RuntimeError("inspecting INSAT HDF requires optional dependency h5py") from error
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(path)
    with h5py.File(path, "r") as handle:
        datasets = []
        def visit(name, value):
            if isinstance(value, h5py.Dataset):
                datasets.append({"path": name, "shape": list(value.shape), "dtype": str(value.dtype),
                                 "attributes": {str(k): InsatHdfProduct._scalar(v) for k, v in value.attrs.items()}})
        handle.visititems(visit)
        return {"file": str(path), "metadata": {str(k): InsatHdfProduct._scalar(v) for k, v in handle.attrs.items()},
                "acquisition_time": (product_time_from_name(path).isoformat() if product_time_from_name(path) else None),
                "datasets": datasets}


def _says_made_up(value) -> bool:
    words = re.split(r"[^a-z]+", value.lower()) if isinstance(value, str) else ()
    return any(word in ("fixture", "sample", "synthetic", "simulated", "mock", "dummy", "test") for word in words)


MAX_PIXEL_DISTANCE_DEG = 0.1  # about 11 km; beyond this a pixel says nothing about the place


class InsatHdfProduct:
    """Read configured HDF datasets and sample the nearest valid pixel."""

    @property
    def synthetic(self) -> bool:
        """True when the file's name or attributes call it a sample, test or fixture."""
        if _says_made_up(self.path.name) or _says_made_up(self.product_name):
            return True
        try:
            metadata = self._load()["metadata"]
        except (OSError, RuntimeError, KeyError):
            return False  # unreadable: it contributes no data either
        return any(_says_made_up(value) for value in metadata.values())

    def __init__(self, path: str | Path, *, latitude_path: str, longitude_path: str,
                 thermal_path: str | None = None, secondary_thermal_path: str | None = None,
                 fog_path: str | None = None, cloud_mask_path: str | None = None,
                 quality_path: str | None = None,
                 fog_positive_values: Sequence[int] | None = None,
                 fog_negative_values: Sequence[int] | None = None,
                 valid_time: datetime | str | None = None, product_name: str = "INSAT"):
        self.path = Path(path)
        self.paths = {"latitude": latitude_path, "longitude": longitude_path}
        if thermal_path:
            self.paths["thermal"] = thermal_path
        if secondary_thermal_path:
            self.paths["secondary_thermal"] = secondary_thermal_path
        if fog_path:
            self.paths["fog"] = fog_path
        if cloud_mask_path:
            self.paths["cloud_mask"] = cloud_mask_path
        if quality_path:
            self.paths["quality"] = quality_path
        parsed_time = product_time_from_name(self.path) if valid_time is None else valid_time
        if parsed_time is None:
            raise ValueError("valid_time is required when it cannot be parsed from the product filename")
        self.valid_time = _utc(parsed_time)
        self.product_name = product_name
        self.fog_positive_values = frozenset(fog_positive_values or ())
        self.fog_negative_values = frozenset(fog_negative_values or ())
        self._loaded = None

    def _load(self):
        if self._loaded is not None:
            return self._loaded
        try:
            import h5py
        except ImportError as error:
            raise RuntimeError("processing INSAT HDF requires optional dependency h5py") from error
        if not self.path.is_file():
            raise FileNotFoundError(self.path)
        with h5py.File(self.path, "r") as handle:
            arrays = {name: self._read_scaled(handle[path]) for name, path in self.paths.items()}
            metadata = {str(key): self._scalar(value) for key, value in handle.attrs.items()}
            arrays["metadata"] = metadata
        self._loaded = arrays
        return arrays

    @staticmethod
    def _scalar(value):
        if hasattr(value, "tolist"):
            value = value.tolist()
        if isinstance(value, bytes):
            return value.decode(errors="replace")
        return value

    @classmethod
    def _read_scaled(cls, dataset):
        import numpy as np
        values = dataset[()].astype(float)
        fill = dataset.attrs.get("_FillValue")
        if fill is not None:
            values[values == float(cls._scalar(fill))] = np.nan
        scale = float(cls._scalar(dataset.attrs.get("scale_factor", 1.0)))
        offset = float(cls._scalar(dataset.attrs.get("add_offset", 0.0)))
        return values * scale + offset

    def sample(self, latitude: float, longitude: float) -> SatelliteFeature:
        arrays = self._load()
        latitudes, longitudes = arrays["latitude"], arrays["longitude"]
        import numpy as np

        if latitudes.ndim == 1 and longitudes.ndim == 1:
            # MOSDAC's documented convention for map-projected L2 products
            # (e.g. 3DIMG_L2C_FOG/3RIMG_L2C_FOG): 1-D HDF5 dimension scales
            # defining a regular grid, not a per-pixel 2-D lat/lon array. Row
            # and column are nearest along each axis independently.
            lat_finite, lon_finite = np.isfinite(latitudes), np.isfinite(longitudes)
            row = int(np.argmin(np.where(lat_finite, np.abs(latitudes - latitude), np.inf)))
            col = int(np.argmin(np.where(lon_finite, np.abs(longitudes - longitude), np.inf)))
            index = (row, col)
            near = (lat_finite[row] and abs(latitudes[row] - latitude) <= MAX_PIXEL_DISTANCE_DEG
                   and lon_finite[col] and abs(longitudes[col] - longitude) <= MAX_PIXEL_DISTANCE_DEG)
        else:
            if latitudes.shape != longitudes.shape:
                raise ValueError("INSAT latitude and longitude grids must have matching shapes")
            squared = (latitudes - latitude) ** 2 + (longitudes - longitude) ** 2
            squared = np.where(np.isfinite(squared), squared, np.inf)
            index = tuple(int(i) for i in np.unravel_index(int(np.argmin(squared)), squared.shape))
            near = squared[index] <= MAX_PIXEL_DISTANCE_DEG ** 2
        if not near:
            return SatelliteFeature(latitude, longitude, self.valid_time, self.product_name, "SATELLITE", quality="MISSING",
                                    synthetic=self.synthetic)
        thermal = float(arrays["thermal"][index]) if "thermal" in arrays else None
        if thermal is not None and not math.isfinite(thermal):
            thermal = None
        difference = None
        if "secondary_thermal" in arrays and thermal is not None:
            other = float(arrays["secondary_thermal"][index])
            difference = thermal - other if math.isfinite(other) else None
        fog_value = arrays.get("fog", [])[index] if "fog" in arrays else None
        cloud_value = arrays.get("cloud_mask", [])[index] if "cloud_mask" in arrays else None
        quality_value = arrays.get("quality", [])[index] if "quality" in arrays else None
        def _int_or_none(value):
            return int(value) if value is not None and math.isfinite(float(value)) else None
        fog_flag = _int_or_none(fog_value)
        cloud_mask = _int_or_none(cloud_value)
        quality_flag = _int_or_none(quality_value)
        indicator = None
        if fog_flag in self.fog_positive_values:
            indicator = 1.0
        elif fog_flag in self.fog_negative_values:
            indicator = 0.0
        # FOG is an official MOSDAC product dataset. Its raw code is retained;
        # an indicator is emitted only when the caller supplies the product's
        # documented positive/negative code mapping.
        return SatelliteFeature(latitude, longitude, self.valid_time, self.product_name, "SATELLITE",
                                brightness_temperature_k=thermal,
                                brightness_temperature_difference_k=difference,
                                fog_indicator=indicator,
                                fog_flag=fog_flag, cloud_mask=cloud_mask, quality_flag=quality_flag,
                                quality="OK" if any(value is not None for value in (thermal, fog_flag, cloud_mask)) else "MISSING",
                                provenance={"file": str(self.path), "pixel_index": index, "metadata": arrays.get("metadata", {})},
                                synthetic=self.synthetic)


class InsatJsonFixture:
    """Small, clearly labelled fixture reader used when MOSDAC files are unavailable."""

    source = "INSAT-fixture"
    synthetic = True  # made-up pixels: anything using them must be flagged as test data

    def __init__(self, payload: dict):
        self.payload = payload
        self.valid_time = _utc(payload["valid_time"])

    @classmethod
    def load(cls, path: str | Path):
        import json
        return cls(json.loads(Path(path).read_text()))

    def sample(self, latitude: float, longitude: float, valid_time=None) -> dict:
        pixels = self.payload.get("pixels", [])
        if not pixels:
            return {"source": self.source, "synthetic": True, "fog_flag": None, "quality": "MISSING"}
        def squared(item):
            return (float(item["lat"]) - latitude) ** 2 + (float(item["lon"]) - longitude) ** 2
        pixel = min(pixels, key=squared)
        if squared(pixel) > MAX_PIXEL_DISTANCE_DEG ** 2:
            return {"source": self.source, "synthetic": True, "fog_flag": None, "quality": "MISSING"}
        return {"source": self.source, "synthetic": True, "data_type": "SYNTHETIC", "valid_time": self.valid_time.isoformat(),
                "fog_flag": pixel.get("fog_flag"), "fog_indicator": pixel.get("fog_indicator", pixel.get("fog_flag")),
                "brightness_temperature_k": pixel.get("brightness_temperature_k"),
                "brightness_temperature_difference_k": pixel.get("brightness_temperature_difference_k"),
                "quality": pixel.get("quality", "UNKNOWN"), "provenance": {"fixture": True, "metadata": self.payload.get("metadata", {})}}


def main() -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Inspect an INSAT HDF5 product")
    parser.add_argument("path")
    args = parser.parse_args()
    import json
    print(json.dumps(inspect_hdf_product(args.path), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
