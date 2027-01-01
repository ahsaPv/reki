"""Local catalogue and persistent radio feature/job storage (stdlib only)."""
import csv
import hashlib
import json
import random
import sqlite3
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from app.config import settings
from app.library_index import identity

GROUPS = ("clap", "acoustic", "style", "mood")
ACTIVE = ("queued", "running")
STALE = 120


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def source_key(path, size, mtime):
    return digest([identity(path), int(size), int(mtime)])


def catalog(cfg=settings):
    """Only numeric IDs from the local SQLite catalogue; never resolve remote IDs."""
    manifest = {}
    file = cfg.data_dir / "manifest.csv"
    if file.is_file():
        with file.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                try:
                    manifest[int(row["id"])] = source_key(row["path"], row["size"], row["mtime_ns"])
                except (KeyError, ValueError, TypeError):
                    continue
    db = sqlite3.connect(cfg.db_path.absolute().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    try:
        try:
            rows = db.execute("SELECT id,path,artist,duration FROM tracks ORDER BY id").fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" not in str(exc):
                raise
            return []
        return [dict(row, manifest=manifest.get(row["id"])) for row in rows
                if isinstance(row["id"], int) and row["id"] >= 0 and row["path"]]
    finally:
        db.close()


def select_sample(rows, count, seed, ids=None):
    if count <= 0:
        return []
    if ids is not None:
        selected = set(ids)
        rows = [r for r in rows if r["id"] in selected]
        if len(rows) != len(selected):
            raise ValueError("Unknown local track ID")
    rng = random.Random(seed)
    buckets = defaultdict(list)
    for row in rows:
        buckets[(row["artist"] or "").casefold()].append(row)
    keys = sorted(buckets)
    rng.shuffle(keys)
    for bucket in buckets.values():
        rng.shuffle(bucket)
    result = []
    while keys and len(result) < count:
        next_keys = []
        for key in keys:
            result.append(buckets[key].pop())
            if len(result) == count:
                break
            if buckets[key]:
                next_keys.append(key)
        keys = next_keys
    return result


@contextmanager
def connect(data=None):
    data = Path(data or settings.data_dir)
    data.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(data / "radio_features.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA foreign_keys=ON")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY,value INTEGER);
        INSERT OR IGNORE INTO meta VALUES ('revision',0);
        CREATE TABLE IF NOT EXISTS sources (
            track_id INTEGER PRIMARY KEY, path_key TEXT NOT NULL, manifest TEXT, fingerprint TEXT);
        CREATE TABLE IF NOT EXISTS features (
            track_id INTEGER, group_name TEXT, version TEXT, fingerprint TEXT,
            metadata TEXT NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(track_id,group_name,version,fingerprint));
        CREATE TABLE IF NOT EXISTS arrays (
            track_id INTEGER, group_name TEXT, version TEXT, fingerprint TEXT,
            name TEXT, dtype TEXT NOT NULL, shape TEXT NOT NULL, data BLOB NOT NULL,
            PRIMARY KEY(track_id,group_name,version,fingerprint,name));
        CREATE TABLE IF NOT EXISTS failures (
            track_id INTEGER, group_name TEXT, version TEXT, fingerprint TEXT,
            kind TEXT NOT NULL, message TEXT NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(track_id,group_name,version,fingerprint));
        CREATE TABLE IF NOT EXISTS model_errors (
            group_name TEXT, version TEXT, message TEXT NOT NULL, updated REAL NOT NULL,
            PRIMARY KEY(group_name,version));
        CREATE TABLE IF NOT EXISTS job_success (
            job_id TEXT, track_id INTEGER, group_name TEXT, version TEXT, fingerprint TEXT,
            PRIMARY KEY(job_id,track_id,group_name,version,fingerprint));
        CREATE TABLE IF NOT EXISTS jobs (
            id TEXT PRIMARY KEY, spec TEXT NOT NULL, state TEXT NOT NULL,
            heartbeat REAL NOT NULL, created REAL NOT NULL, cancel INTEGER DEFAULT 0,
            progress TEXT NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS only_one_job ON jobs((1))
            WHERE state IN ('queued','running');
        """)
        yield db
        db.commit()
    except BaseException:
        db.rollback()
        raise
    finally:
        db.close()


def bump(db):
    db.execute("UPDATE meta SET value=value+1 WHERE key='revision'")


def observe(db, row, fingerprint):
    values = (row["id"], digest(identity(row["path"])), row["manifest"], fingerprint)
    old = db.execute("SELECT * FROM sources WHERE track_id=?", (row["id"],)).fetchone()
    if old is None or tuple(old) != values:
        db.execute("INSERT OR REPLACE INTO sources VALUES (?,?,?,?)", values)
        bump(db)


def load_feature(db, tid, group, version, fp):
    """Phase-two reader: caller must supply a freshly verified source fingerprint.

    Never falls back to another fingerprint, group version or profile.
    """
    import numpy as np
    key = (tid, group, version, fp)
    row = db.execute("SELECT metadata FROM features WHERE track_id=? AND group_name=? AND version=? AND fingerprint=?",key).fetchone()
    if row is None:
        return None
    arrays = {}
    for a in db.execute("SELECT name,dtype,shape,data FROM arrays WHERE track_id=? AND group_name=? AND version=? AND fingerprint=?",key):
        if a['dtype'] != '<f4':
            raise ValueError("Unsupported array dtype")
        v = np.frombuffer(a['data'],dtype='<f4').reshape(json.loads(a['shape'])).copy()
        if not np.isfinite(v).all():
            raise ValueError("Corrupt array")
        arrays[a['name']] = v
    return json.loads(row['metadata']), arrays


def has(db, tid, group, version, fp):
    return db.execute("SELECT 1 FROM features WHERE track_id=? AND group_name=? AND version=? AND fingerprint=?",
                      (tid, group, version, fp)).fetchone() is not None


def failed(db, tid, group, version, fp):
    return db.execute("SELECT 1 FROM failures WHERE track_id=? AND group_name=? AND version=? AND fingerprint=?",
                      (tid, group, version, fp)).fetchone() is not None


def save(db, tid, group, version, fp, metadata, arrays):
    import numpy as np
    key = (tid, group, version, fp)
    encoded = []
    for name, value in arrays.items():
        a = np.asarray(value, dtype="<f4")
        if not a.size or not np.isfinite(a).all():
            raise ValueError("Invalid feature array")
        encoded.append((*key, name, "<f4", json.dumps(a.shape), a.tobytes()))
    db.execute("INSERT OR REPLACE INTO features VALUES (?,?,?,?,?,?)",
               (*key, json.dumps(metadata, allow_nan=False), time.time()))
    db.execute("DELETE FROM arrays WHERE track_id=? AND group_name=? AND version=? AND fingerprint=?", key)
    db.executemany("INSERT INTO arrays VALUES (?,?,?,?,?,?,?,?)", encoded)
    # A failed stat has no fingerprint. Clear it once this group has been saved.
    db.execute("DELETE FROM failures WHERE track_id=? AND group_name=? AND version=? "
               "AND fingerprint IN (?, '')", key)
    bump(db)


def record_failure(db, tid, group, version, fp, kind, message):
    db.execute("INSERT OR REPLACE INTO failures VALUES (?,?,?,?,?,?,?)",
               (tid, group, version, fp or "", kind, message, time.time()))


class Conflict(Exception):
    pass


def create_job(spec, data=None):
    now = time.time()
    jid = uuid.uuid4().hex
    with connect(data) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE jobs SET state='interrupted' WHERE state IN ('queued','running') AND heartbeat<?",
                   (now - STALE,))
        try:
            db.execute("INSERT INTO jobs(id,spec,state,heartbeat,created,progress) VALUES (?,?,?,?,?,?)",
                       (jid, json.dumps(spec), "queued", now, now, "{}"))
        except sqlite3.IntegrityError as exc:
            raise Conflict("Another radio job is active") from exc
    return jid


def status(jid=None, data=None):
    with connect(data) as db:
        if jid:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        else:
            row = db.execute("SELECT * FROM jobs ORDER BY created DESC LIMIT 1").fetchone()
        if not row:
            return None
        result = dict(row)
        result["spec"] = json.loads(result["spec"])
        result.update(json.loads(result.pop("progress")))
        if result["state"] in ACTIVE and time.time() - result["heartbeat"] > STALE:
            result["state"] = "interrupted"
        return result


def cancel(jid, data=None):
    with connect(data) as db:
        return bool(db.execute("UPDATE jobs SET cancel=1 WHERE id=? AND state IN ('queued','running')",
                               (jid,)).rowcount)


def update_job(jid, progress, state="running", data=None):
    with connect(data) as db:
        return bool(db.execute("UPDATE jobs SET heartbeat=?,progress=?,state=? WHERE id=? AND state IN ('queued','running')",
                               (time.time(), json.dumps(progress, allow_nan=False), state, jid)).rowcount)


@contextmanager
def process_lock(data):
    """OS lock released on process death, even if a stale heartbeat was reclaimed."""
    p = Path(data) / "radio-worker.lock"
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a+b") as f:
        f.seek(0, 2)
        if f.tell() == 0:
            f.write(b"0")
            f.flush()
        f.seek(0)
        if __import__("os").name == "nt":
            import msvcrt
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Conflict("Radio worker already running") from exc
        else:
            import fcntl
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise Conflict("Radio worker already running") from exc
        yield
 
def requeue(jid, data=None):
    """Continue failed/cancelled/stale work under the same ID and checkpoint keys."""
    with connect(data) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("UPDATE jobs SET state='interrupted' WHERE state IN ('queued','running') AND heartbeat<?",
                   (time.time()-STALE,))
        try:
            changed = db.execute("UPDATE jobs SET state='queued',cancel=0,heartbeat=?,created=? "
                                 "WHERE id=? AND state IN ('interrupted','cancelled','failed')",
                                 (time.time(),time.time(),jid)).rowcount
        except sqlite3.IntegrityError as exc:
            raise Conflict("Another radio job is active") from exc
        if not changed:
            raise ValueError("Only interrupted, cancelled or failed jobs can be resumed")
