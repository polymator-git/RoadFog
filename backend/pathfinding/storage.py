"""Where FogRoute keeps its data, and whether that place is usable right now.

Bulk data can live on removable or slow storage; caches stay on fast local disk.

``FOGROUTE_DATA_DIR`` (default ``$XDG_DATA_HOME/fogroute``)
    ``datasets/``       raw OSM extracts (``.osm.pbf``) and boundary files
    ``stores/``         built regional SQLite stores
    ``preprocessing/``  ingestion scratch: partial downloads, stores being built
``FOGROUTE_CACHE_DIR`` (default ``$XDG_CACHE_HOME/fogroute``)
    small caches that are read often, such as Overpass graphs

Both may also be set in ``backend/.env``; real environment variables win.
A configured data directory is never created: if it is missing, the drive
holding it is probably not mounted, and creating it would silently fill the
internal disk instead.

    python -m pathfinding.storage    # show the layout and whether it is usable
"""

import errno
import json
import os
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
PROBE_TIMEOUT_S = 5.0
# Part of the name, so that building a newer format never overwrites the store an
# older release is still using.
STORE_SUFFIX = ".v2.sqlite"
_env_loaded = False


class StorageUnavailableError(RuntimeError):
    """Configured storage is missing, unresponsive, unwritable or full."""


def _load_env_file() -> None:
    global _env_loaded
    if _env_loaded:
        return
    _env_loaded = True
    if ENV_FILE.is_file():
        from dotenv import load_dotenv

        load_dotenv(ENV_FILE, override=False)


def load_env_file() -> None:
    """Read ``backend/.env`` once (real environment variables win)."""
    _load_env_file()


def _env_path(name: str) -> Path | None:
    _load_env_file()
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else None


def cache_dir() -> Path:
    """Fast local cache root (never on the data drive unless configured so)."""
    configured = _env_path("FOGROUTE_CACHE_DIR")
    if configured:
        return configured
    base = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(base) / "fogroute"


def probe(path: Path, *, timeout: float = PROBE_TIMEOUT_S, writable: bool = False) -> None:
    """Raise StorageUnavailableError unless ``path`` is a responsive directory.

    The check runs in a daemon thread, so a hung mount costs ``timeout``
    seconds instead of blocking the caller forever.
    """
    result: dict = {}

    def check():
        try:
            result["is_dir"] = path.is_dir()
            result["exists"] = result["is_dir"] or path.exists()
            result["writable"] = os.access(path, os.W_OK | os.X_OK)
        except OSError as error:
            result["error"] = error

    worker = threading.Thread(target=check, name="fogroute-storage-probe", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise StorageUnavailableError(
            f"{path} did not respond within {timeout:.0f} s; the drive may be hung or disconnecting"
        )
    if "error" in result:
        raise StorageUnavailableError(f"{path} is not accessible: {result['error']}") from result["error"]
    if not result["exists"]:
        raise StorageUnavailableError(
            f"{path} does not exist; is the drive mounted? (FOGROUTE_DATA_DIR)"
        )
    if not result["is_dir"]:
        raise StorageUnavailableError(f"{path} is not a directory")
    if writable and not result["writable"]:
        raise StorageUnavailableError(f"{path} is not writable")


def require_free(path: Path, needed_bytes: int, what: str) -> None:
    free = shutil.disk_usage(path).free
    if free < needed_bytes:
        raise StorageUnavailableError(
            f"{what} needs about {needed_bytes / 1e9:.1f} GB at {path}, only {free / 1e9:.1f} GB free"
        )


@dataclass(frozen=True)
class DataLayout:
    root: Path
    configured: bool = False  # True when the root came from FOGROUTE_DATA_DIR

    @property
    def datasets(self) -> Path:
        return self.root / "datasets"

    @property
    def stores(self) -> Path:
        return self.root / "stores"

    @property
    def preprocessing(self) -> Path:
        return self.root / "preprocessing"

    def store(self, region_id: str) -> Path:
        return self.stores / f"{region_id}{STORE_SUFFIX}"

    def check(self, *, timeout: float = PROBE_TIMEOUT_S) -> "DataLayout":
        """Readable now? A default root that was never created counts as empty."""
        if self.configured or self.root.exists():
            probe(self.root, timeout=timeout)
        return self

    def prepare(self, *, timeout: float = PROBE_TIMEOUT_S) -> "DataLayout":
        """Make the subdirectories, for writing. Never creates a configured root."""
        if not self.configured:
            self.root.mkdir(parents=True, exist_ok=True)
        probe(self.root, timeout=timeout, writable=True)
        for directory in (self.datasets, self.stores, self.preprocessing):
            directory.mkdir(exist_ok=True)
        return self


def data_layout(root: Path | str | None = None) -> DataLayout:
    if root is not None:
        return DataLayout(Path(root).expanduser(), configured=True)
    configured = _env_path("FOGROUTE_DATA_DIR")
    if configured:
        return DataLayout(configured, configured=True)
    base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share"
    return DataLayout(Path(base) / "fogroute")


def move_into_place(source: Path, target: Path) -> None:
    """Atomically replace ``target`` with ``source``, copying first if they
    are on different filesystems."""
    try:
        os.replace(source, target)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        incoming = target.with_name(target.name + ".incoming")
        try:
            shutil.copyfile(source, incoming)
            os.replace(incoming, target)
        finally:
            incoming.unlink(missing_ok=True)
        source.unlink()


def status(layout: DataLayout | None = None) -> dict:
    layout = layout or data_layout()
    report = {"data_dir": str(layout.root), "configured": layout.configured, "cache_dir": str(cache_dir())}
    try:
        layout.check()
    except StorageUnavailableError as error:
        return {**report, "available": False, "error": str(error)}
    if not layout.root.exists():
        return {**report, "available": True, "stores": {}, "datasets": []}
    usage = shutil.disk_usage(layout.root)
    return {
        **report,
        "available": True,
        "free_gb": round(usage.free / 1e9, 1),
        "datasets": sorted(p.name for p in layout.datasets.glob("*") if p.is_file()),
        "stores": {
            p.name.removesuffix(STORE_SUFFIX): round(p.stat().st_size / 1e6, 1)
            for p in sorted(layout.stores.glob(f"*{STORE_SUFFIX}"))
        },
        "leftover_preprocessing": sorted(p.name for p in layout.preprocessing.glob("*")),
    }


def main() -> int:
    report = status()
    print(json.dumps(report, indent=2))
    return 0 if report["available"] else 1


if __name__ == "__main__":
    sys.exit(main())


READ_BLOCK = 8 << 20


def read_ahead(paths, stop=lambda: False) -> int:
    """Read files once from start to end so the operating system has them in
    memory. A first corridor otherwise seeks all over a store, which takes a
    hard disk far longer than reading all of it in order. Returns the bytes
    read; a file that cannot be read is left to the request that needs it."""
    total, block = 0, bytearray(READ_BLOCK)
    for path in paths:
        try:
            with open(path, "rb", buffering=0) as file:
                while not stop() and (count := file.readinto(block)):
                    total += count
        except OSError:
            continue
    return total
