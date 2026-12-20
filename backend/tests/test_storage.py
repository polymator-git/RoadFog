import os
import sqlite3
import threading
import time

import pytest

from pathfinding import storage
from pathfinding.corridor import CorridorSpec
from pathfinding.ingest import build_store, main
from pathfinding.regions import RegionConfig, RegionRegistry
from pathfinding.storage import StorageUnavailableError, data_layout, probe
from pathfinding.store import RegionalGraphProvider, connect_readonly
from tests.test_store import DESTINATION, ORIGIN, osm_xml


@pytest.fixture
def clean_env(monkeypatch):
    monkeypatch.delenv("FOGROUTE_DATA_DIR", raising=False)
    monkeypatch.delenv("FOGROUTE_CACHE_DIR", raising=False)
    monkeypatch.setattr(storage, "_env_loaded", True)  # ignore any local backend/.env
    return monkeypatch


def build_sample(root):
    root.mkdir(parents=True, exist_ok=True)  # the "mounted drive"
    source = root / "sample.osm"
    source.write_text(osm_xml())
    layout = data_layout(root).prepare()
    build_store(source, layout.store("sample"), region="sample", work_dir=layout.preprocessing)
    return layout


@pytest.mark.parametrize("name", ["New Volume", "odd ?#% name"])
def test_paths_with_spaces_and_uri_characters(tmp_path, name):
    layout = build_sample(tmp_path / name / "FogRoute")
    provider = RegionalGraphProvider(layout.store("sample"))
    graph = provider.corridor(ORIGIN, DESTINATION, CorridorSpec())
    assert graph.edges
    assert list(layout.preprocessing.iterdir()) == []  # build left nothing behind


def test_layout_from_environment(clean_env, tmp_path):
    root = tmp_path / "Ext Drive" / "FogRoute"
    clean_env.setenv("FOGROUTE_DATA_DIR", str(root))
    layout = data_layout()
    assert layout.configured and layout.root == root
    assert layout.store("x") == root / "stores" / "x.v2.sqlite"
    assert layout.datasets == root / "datasets"


def test_default_layout_is_local(clean_env, tmp_path):
    clean_env.setenv("XDG_DATA_HOME", str(tmp_path))
    layout = data_layout()
    assert not layout.configured and layout.root == tmp_path / "fogroute"
    layout.check()  # an unbuilt default root is simply empty
    layout.prepare()
    assert layout.stores.is_dir()


def test_env_file_does_not_override_real_environment(clean_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(f'FOGROUTE_DATA_DIR="{tmp_path / "from file"}"\n')
    clean_env.setattr(storage, "ENV_FILE", env_file)
    clean_env.setattr(storage, "_env_loaded", False)
    clean_env.setenv("FOGROUTE_DATA_DIR", str(tmp_path / "from env"))
    assert data_layout().root == tmp_path / "from env"
    clean_env.delenv("FOGROUTE_DATA_DIR")
    clean_env.setattr(storage, "_env_loaded", False)
    assert data_layout().root == tmp_path / "from file"


def test_unmounted_drive_is_reported_and_never_created(clean_env, tmp_path):
    missing = tmp_path / "media" / "New Volume" / "FogRoute"
    clean_env.setenv("FOGROUTE_DATA_DIR", str(missing))
    registry = RegionRegistry({"sample": RegionConfig("sample", "Sample", "x")})
    with pytest.raises(StorageUnavailableError, match="mounted"):
        registry.available()
    with pytest.raises(StorageUnavailableError):
        data_layout().prepare()
    assert not (tmp_path / "media").exists()


def test_ingest_cli_refuses_missing_data_dir(tmp_path):
    source = tmp_path / "sample.osm"
    source.write_text(osm_xml())
    config = tmp_path / "regions.toml"
    config.write_text('[regions.sample]\nname = "Sample"\nsource_url = "https://example.invalid/x.pbf"\n')
    assert main(["sample", "--pbf", str(source), "--config", str(config), "--data-dir", str(tmp_path / "gone")]) == 2
    assert not (tmp_path / "gone").exists()


def test_store_removed_after_open(tmp_path):
    layout = build_sample(tmp_path / "drive")
    provider = RegionalGraphProvider(layout.store("sample"))
    layout.store("sample").rename(tmp_path / "elsewhere.sqlite")
    with pytest.raises(FileNotFoundError):
        provider.corridor(ORIGIN, DESTINATION, CorridorSpec())
    layout.stores.rename(tmp_path / "stores-gone")
    with pytest.raises(StorageUnavailableError):
        provider.corridor(ORIGIN, DESTINATION, CorridorSpec())


def test_hung_storage_times_out(monkeypatch, tmp_path):
    release = threading.Event()
    real_is_dir = type(tmp_path).is_dir

    def hang(self):
        if self == tmp_path:
            release.wait(5)
        return real_is_dir(self)

    monkeypatch.setattr(type(tmp_path), "is_dir", hang)
    started = time.monotonic()
    try:
        with pytest.raises(StorageUnavailableError, match="did not respond"):
            probe(tmp_path, timeout=0.2)
    finally:
        release.set()
    assert time.monotonic() - started < 2


def test_unwritable_root(tmp_path):
    root = tmp_path / "ro"
    root.mkdir()
    os.chmod(root, 0o555)
    try:
        if os.access(root, os.W_OK):
            pytest.skip("running as root")
        with pytest.raises(StorageUnavailableError, match="not writable"):
            data_layout(root).prepare()
    finally:
        os.chmod(root, 0o755)


def test_insufficient_space(monkeypatch, tmp_path):
    monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: type("U", (), {"free": 10})())
    with pytest.raises(StorageUnavailableError, match="GB"):
        build_sample(tmp_path)


def test_connections_are_closed(tmp_path):
    layout = build_sample(tmp_path)
    conn = connect_readonly(layout.store("sample"))
    conn.close()
    with pytest.raises(sqlite3.ProgrammingError):
        conn.execute("SELECT 1")
    with pytest.raises(sqlite3.OperationalError):
        connect_readonly(layout.store("sample")).execute("CREATE TABLE t (x)")


def test_status_report(tmp_path):
    layout = build_sample(tmp_path / "With Space")
    report = storage.status(layout)
    assert report["available"] and "sample" in report["stores"]
    gone = storage.status(data_layout(tmp_path / "nope"))
    assert not gone["available"] and "mounted" in gone["error"]


def test_read_ahead_reads_whole_files_and_skips_missing_ones(tmp_path):
    from pathfinding.storage import read_ahead
    (tmp_path / "a").write_bytes(b"x" * 1000)
    assert read_ahead([tmp_path / "gone", tmp_path / "a"]) == 1000
    assert read_ahead([tmp_path / "a"], stop=lambda: True) == 0


def test_read_ahead_runs_at_start_up_only_when_asked(monkeypatch):
    import main
    from fastapi.testclient import TestClient
    seen = []
    monkeypatch.setattr(main, "read_ahead", lambda paths, stop: seen.append([p.name for p in paths]))
    monkeypatch.delenv("FOGROUTE_READ_AHEAD", raising=False)
    with TestClient(main.app):
        pass
    assert not seen
    monkeypatch.setenv("FOGROUTE_READ_AHEAD", "1")
    with TestClient(main.app) as client:
        assert client.get("/").status_code == 200
    for thread in __import__("threading").enumerate():
        if thread.name == "read-ahead":
            thread.join(5)
    assert len(seen) == 1 and all(name.endswith(".sqlite") for name in seen[0])
