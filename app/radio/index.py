"""Read-only adapters for the phase-one feature cache and the old CLAP files."""

import json
import math
import sqlite3
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from contextlib import closing
from functools import lru_cache
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import numpy as np

from app.library_index import identity

from . import store
from .jobs import profile
from .ranking import RadioError
from .similarity import FORMULA, Index, Track, unit


def readonly(path):
    conn = sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def stamp(path):
    try:
        s = path.stat()
        return s.st_ino, s.st_size, s.st_mtime_ns
    except FileNotFoundError:
        return None


def verify(paths, expected):
    if not expected:
        return set()
    helper = Path(__file__).with_name("check_sources.py")
    filenames = [paths[tid] for tid in expected]
    try:
        stat = subprocess.run(
            [sys.executable, "-I", "-S", str(helper)],
            shell=False,
            input=json.dumps(filenames).encode(),
            timeout=45,
            capture_output=True,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RadioError("Не удалось проверить доступность файлов библиотеки") from exc
    return {
        tid
        for tid, attrs in zip(expected, json.loads(stat.stdout), strict=True)
        if attrs and store.source_key(paths[tid], *attrs) == expected[tid]
    }


class Catalog:
    def __init__(self, cfg):
        rows = store.catalog(cfg)
        self.paths = {r["id"]: r["path"] for r in rows}
        self.manifest = {r["id"]: r["manifest"] for r in rows}
        self.revision = store.digest([(r["id"], identity(r["path"]), r["manifest"]) for r in rows])
        self.tracks, self.embedded = [], set()
        if not rows:
            raise RadioError("Локальная библиотека пуста")
        with readonly(cfg.db_path) as db:
            details = {r["id"]: dict(r) for r in db.execute("SELECT * FROM tracks")}
        for r in rows:
            tid = r["id"]
            d = details[tid]
            key = identity(r["path"])
            path = PurePosixPath(r["path"].replace(chr(92), "/"))
            duration = float(r["duration"] or 0)
            self.tracks.append(
                Track(
                    tid,
                    d.get("title") or path.stem,
                    r["artist"] or "",
                    path.parent.name,
                    duration if math.isfinite(duration) else 0,
                    key,
                    key.rpartition("/")[0],
                )
            )
            if d.get("has_embedding"):
                self.embedded.add(tid)
        self.key = store.digest(
            [self.revision, [(t.title, t.artist, t.duration) for t in self.tracks], sorted(self.embedded)]
        )


@lru_cache(2)
def _catalog(db_path, data_dir, signature):
    return Catalog(SimpleNamespace(db_path=db_path, data_dir=data_dir))


def catalog(cfg):
    files = (cfg.db_path, Path(str(cfg.db_path) + "-wal"), cfg.data_dir / "manifest.csv")
    return _catalog(cfg.db_path, cfg.data_dir, tuple(stamp(p) for p in files))


def legacy(cfg, cat, signature):
    if None in signature:
        raise RadioError("Старый CLAP недоступен. Нужны ids.npy и embeddings.npy")
    try:
        ids = np.load(cfg.ids_path, allow_pickle=False)
        vectors = np.load(cfg.embeddings_path, allow_pickle=False)
        if (
            not isinstance(ids, np.ndarray)
            or not isinstance(vectors, np.ndarray)
            or ids.ndim != 1
            or ids.dtype.kind not in "iu"
            or not len(ids)
            or vectors.ndim != 2
            or vectors.dtype.kind != "f"
            or not vectors.shape[1]
            or len(ids) != len(vectors)
            or len(set(ids.tolist())) != len(ids)
            or set(ids.tolist()) != cat.embedded
        ):
            raise ValueError("Invalid old index")
        matrix = unit(vectors)
    except (OSError, ValueError, EOFError, OverflowError) as exc:
        raise RadioError("Старый CLAP повреждён или ID не совпадают с каталогом") from exc
    if signature != (stamp(cfg.ids_path), stamp(cfg.embeddings_path)):
        raise RadioError("Старый CLAP изменился во время загрузки. Повторите запрос")
    info = {
        "profile_id": "legacy",
        "formula": "cosine",
        "catalogue_revision": cat.revision,
        "index_revision": store.digest([signature, cat.revision]),
        "versions": {"clap": "legacy"},
    }
    index = Index(cat.tracks, info)
    column = np.full((index.size, vectors.shape[1]), np.nan, np.float32)
    column[[index.row[t] for t in ids.tolist()]] = matrix
    index.columns["clap_mean"] = column
    index.fingerprints = {}
    return index.finish()


def build(db, cat, info):
    current = {}
    for r in db.execute("SELECT * FROM sources WHERE fingerprint IS NOT NULL"):
        tid = r["track_id"]
        if (
            tid in cat.paths
            and r["manifest"] == cat.manifest[tid]
            and r["path_key"] == store.digest(identity(cat.paths[tid]))
        ):
            current[tid] = r["fingerprint"]
    # No audio reads. Stat in a bounded child before loading any feature blobs.
    verified = verify(cat.paths, current)
    info["unverified"] = len(current) - len(verified)
    index = Index(cat.tracks, info)
    index.retry_at = time.monotonic() + 30
    index.fingerprints = {tid: current[tid] for tid in verified}
    info["snapshot_id"] = store.digest([info["index_revision"], info["profile_id"], sorted(index.fingerprints.items())])
    for group, version in info["versions"].items():
        rows = db.execute(
            "SELECT track_id,fingerprint FROM features WHERE group_name=? AND version=?", (group, version)
        )
        for tid, fp in rows:
            if tid not in verified or current[tid] != fp:
                continue
            try:
                meta, arrays = store.load_feature(db, tid, group, version, fp)
                index.put(index.row[tid], group, meta, arrays)
            except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                index.invalid += 1
    return index.finish()


class Cache:
    """Bounded process-local immutable snapshots. Build once across concurrent requests."""

    def __init__(self):
        self.lock = threading.Lock()
        self.entries = OrderedDict()

    def clear(self):
        with self.lock:
            self.entries.clear()
            _catalog.cache_clear()

    def get(self, cfg, cat, spec):
        with self.lock:
            if spec.preset == "legacy":
                sig = stamp(cfg.ids_path), stamp(cfg.embeddings_path)
                key = (cat.key, cfg.ids_path, cfg.embeddings_path, sig)
                if key not in self.entries:
                    self.entries[key] = legacy(cfg, cat, sig)
            else:
                windows = spec.windows
                pid, groups = profile(windows, cfg)
                if spec.profile_id and pid != spec.profile_id and "windows" not in spec.model_fields_set:
                    for windows in (3, 7):
                        pid, groups = profile(windows, cfg)
                        if pid == spec.profile_id:
                            break
                if spec.profile_id and pid != spec.profile_id:
                    raise RadioError(
                        "Профиль изменился. Обновите /api/radio/features для выбранных windows"
                    )
                path = cfg.data_dir / "radio_features.sqlite3"
                if not path.is_file():
                    raise RadioError("Нет локальных признаков. Сначала выполните анализ в Full")
                with readonly(path) as db:
                    db.execute("BEGIN")
                    rev = db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0]
                    key = (cat.key, path, path.stat().st_ino, pid, rev, FORMULA)
                    old = self.entries.get(key)
                    if old is None or (old.info["unverified"] and time.monotonic() >= old.retry_at):
                        info = {
                            "profile_id": pid,
                            "windows": windows,
                            "revision": rev,
                            "catalogue_revision": cat.revision,
                            "formula": FORMULA,
                            "index_revision": store.digest([rev, cat.revision]),
                            "versions": {g: v["version"] for g, v in groups.items()},
                        }
                        self.entries[key] = build(db, cat, info)
            self.entries.move_to_end(key)
            while len(self.entries) > 3:
                self.entries.popitem(last=False)
            return self.entries[key]


cache = Cache()
