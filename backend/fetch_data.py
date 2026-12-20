"""Download FogRoute's runtime data from S3 into FOGROUTE_DATA_DIR, then exit.

Run by docker-entrypoint.sh before the API starts. Does nothing unless
FOGROUTE_DATA_BUCKET is set (local runs mount /data instead). Exits non-zero on
any failure so the container fails visibly rather than serving without data.
Files already present with the right size are skipped.
"""
import os
import sys
from pathlib import Path

import boto3

# S3 key -> path under FOGROUTE_DATA_DIR. Road stores are chosen by
# FOGROUTE_STORES (comma-separated region ids from pathfinding/regions.toml).
OBSERVATIONS = (
    "observations/METAR_2025_2026.csv",
    "observations/north_india_stations.csv",
)
STORE_SUFFIX = ".v2.sqlite"  # pathfinding.storage.STORE_SUFFIX
DEFAULT_STORES = "india-northern"


def files() -> list[str]:
    regions = [r.strip() for r in os.environ.get("FOGROUTE_STORES", DEFAULT_STORES).split(",") if r.strip()]
    if not regions:
        raise ValueError("FOGROUTE_STORES names no road store")
    return [f"stores/{region}{STORE_SUFFIX}" for region in regions] + list(OBSERVATIONS)


def main() -> int:
    bucket = os.environ.get("FOGROUTE_DATA_BUCKET", "").strip()
    if not bucket:
        print("fetch_data: FOGROUTE_DATA_BUCKET not set; using whatever is mounted", flush=True)
        return 0
    root = Path(os.environ.get("FOGROUTE_DATA_DIR", "/data"))
    s3 = boto3.client("s3")
    for key in files():
        target = root / key
        target.parent.mkdir(parents=True, exist_ok=True)
        size = s3.head_object(Bucket=bucket, Key=key)["ContentLength"]
        if target.is_file() and target.stat().st_size == size:
            print(f"fetch_data: {key} already present", flush=True)
            continue
        part = target.with_name(target.name + ".part")
        print(f"fetch_data: downloading s3://{bucket}/{key} ({size / 1e6:.1f} MB)", flush=True)
        s3.download_file(bucket, key, str(part))
        if part.stat().st_size != size:
            print(f"fetch_data: {key} incomplete", file=sys.stderr, flush=True)
            return 1
        part.replace(target)
    print("fetch_data: done", flush=True)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:  # missing object, no permission, no network: fail loudly
        print(f"fetch_data: FAILED: {error!r}", file=sys.stderr, flush=True)
        sys.exit(1)
