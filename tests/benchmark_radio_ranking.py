"""Opt-in synthetic benchmark. Creates no files in the configured Reki library."""

import argparse
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=2000)
    args = parser.parse_args()
    if not 30 <= args.count <= 20000:
        parser.error("count must be 30..20000")
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        os.environ.update(
            REKI_BASE_DIR=tmp,
            REKI_DATA_DIR=tmp,
            REKI_DB_PATH=str(root / "tracks.db"),
            STORAGE_PROVIDER="local",
            CATALOG_PROVIDER="local",
            SUBSONIC_USERNAME="bench",
            SUBSONIC_PASSWORD="test-only",
        )
        measure(root, args.count)


def measure(root, n):
    import numpy as np
    from fastapi.testclient import TestClient

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import api
    from app.radio import store
    from app.radio.jobs import profile

    rng = np.random.default_rng(42)
    pid, groups = profile(5, api.settings)
    classes = [f"style {i}" for i in range(400)]
    with closing(sqlite3.connect(root / "tracks.db")) as db, db, store.connect(root) as cache:
        db.execute("CREATE TABLE tracks(id INTEGER PRIMARY KEY,path,artist,title,duration,has_embedding)")
        for i in range(n):
            p = root / f"{i}.wav"
            p.touch()
            db.execute("INSERT INTO tracks VALUES (?,?,?,?,?,0)", (i, str(p), str(i % 20), str(i), 180))
            fp = store.source_key(str(p), 0, p.stat().st_mtime_ns)
            store.observe(cache, {"id": i, "path": str(p), "manifest": None}, fp)

            def put(group, meta, i=i, fp=fp, **arrays):
                store.save(cache, i, group, groups[group]["version"], fp, meta, arrays)

            x = rng.normal(size=(5, 512)).astype(np.float32)
            x /= np.linalg.norm(x, axis=1, keepdims=True)
            put("clap", {}, mean=x.mean(0), windows=x, positions=np.arange(5))
            put("style", {"classes": classes}, mean=rng.random(400))
            put("mood", {}, mean=rng.uniform(1, 9, 2))
            put(
                "acoustic",
                {
                    "bpm": float(rng.uniform(65, 180)),
                    "tempo_confidence": 0.9,
                    "key": i % 12,
                    "key_gap": 0.1,
                    "key_correlation": 0.8,
                    "mode": "minor" if i % 2 else "major",
                    "rms_dbfs_median": float(rng.normal(-20, 4)),
                    "rms_dbfs_iqr": float(rng.random() * 5),
                    "attacks_per_second": float(rng.random() * 6),
                },
            )
    body = {"track_ids": [0], "profile_id": pid, "limit": 20, "explain": True}
    elapsed = []
    with TestClient(api.app) as client:
        for i in range(6):
            start = time.perf_counter()
            response = client.post("/api/radio/preview", auth=("bench", "test-only"), json=body)
            elapsed.append(time.perf_counter() - start)
            response.raise_for_status()
            if i == 0:
                first = response.json()
                assert first["diagnostics"]["candidates"] == n - 1 and len(first["items"]) == 20
            else:
                assert response.json() == first
    print(f"{n} tracks, cold {elapsed[0]:.3f}s, median of five warm {statistics.median(elapsed[1:]):.3f}s")


if __name__ == "__main__":
    main()
