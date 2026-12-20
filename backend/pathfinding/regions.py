"""Configured regional datasets and selection of one for a query.

Regions are data, listed in ``regions.toml``; adding coverage means adding an
entry and building its store, not changing code.
"""

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .corridor import CoverageError
from .schemas import Coordinate
from .storage import data_layout
from .store import RegionalGraphProvider

DEFAULT_CONFIG = Path(__file__).with_name("regions.toml")


@dataclass(frozen=True)
class RegionConfig:
    id: str
    name: str
    source_url: str
    poly_url: str | None = None
    timezone: str | None = None  # default display timezone for the region
    default_speeds_kph: dict = field(default_factory=dict)  # overrides travel_time defaults
    min_connected: float = 0.0  # least share of the main roads in one piece for a new store to be published


def load_regions(path: Path | str = DEFAULT_CONFIG) -> dict[str, RegionConfig]:
    with open(path, "rb") as handle:
        raw = tomllib.load(handle)
    return {rid: RegionConfig(id=rid, **values) for rid, values in raw.get("regions", {}).items()}


def data_dir() -> Path:
    return data_layout().root


def store_path(region_id: str, root: Path | None = None) -> Path:
    return data_layout(root).store(region_id)


class RegionRegistry:
    """Finds the built regional store that covers a query.

    Raises StorageUnavailableError, not CoverageError, when the data
    directory is configured but cannot be read (for example, drive unplugged).
    """

    def __init__(self, configs: dict[str, RegionConfig], root: Path | None = None, **provider_options):
        self.configs = configs
        self.layout = data_layout(root)
        self.root = self.layout.root
        self._options = provider_options
        self._providers: dict[str, RegionalGraphProvider] = {}

    def available(self) -> list[str]:
        self.layout.check()
        return sorted(r for r in self.configs if self.layout.store(r).exists())

    def provider(self, region_id: str) -> RegionalGraphProvider:
        if region_id not in self._providers:
            self._providers[region_id] = RegionalGraphProvider(
                self.layout.store(region_id), **self._options
            )
        return self._providers[region_id]

    def select(self, origin: Coordinate, destination: Coordinate) -> RegionalGraphProvider:
        """The smallest built region containing both points.

        Routes crossing region boundaries are not supported yet.
        """
        built = self.available()
        providers = [self.provider(r) for r in built]
        covering = [p for p in providers if p.covers(origin) and p.covers(destination)]
        if not covering:
            raise self._coverage_error(providers, {"origin": origin, "destination": destination})
        return min(covering, key=lambda p: (p.meta["area_km2"], p.region))

    def _coverage_error(self, providers: list[RegionalGraphProvider], points: dict[str, Coordinate]) -> CoverageError:
        """Says which point is the problem and why. Region names only: this
        reaches API clients, so it must not carry paths."""
        from .country import in_india
        names = [self.configs[p.region].name if p.region in self.configs else p.region for p in providers]
        facts = {role: {"in_india": in_india(point), "covered": any(p.covers(point) for p in providers)}
                 for role, point in points.items()}
        both = " and ".join(points)
        abroad = [role for role, f in facts.items() if not f["in_india"]]
        if abroad:
            which = both if len(abroad) == len(points) else abroad[0]
            return CoverageError(f"The {which} {'are' if len(abroad) > 1 else 'is'} outside India. "
                                 "FogRoute plans drives within India.",
                                 code="outside_india", points=facts, regions=names)
        uncovered = [role for role, f in facts.items() if not f["covered"]]
        maps = ", ".join(names) or "none"
        if not providers:
            message = "This server has no road map installed."
        elif uncovered:
            which = both if len(uncovered) == len(points) else uncovered[0]
            message = (f"The {which} {'are' if len(uncovered) > 1 else 'is'} in India but outside the road map"
                       f" this server has ({maps}).")
        else:
            message = (f"The {both} are on different road maps ({maps}), and routes between road maps are"
                       " not supported yet.")
        return CoverageError(message, code="outside_coverage", points=facts, regions=names)
