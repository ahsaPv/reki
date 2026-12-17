"""Persistent track identity and validation shared by scan, extract and merge."""
import hashlib
import json
import sqlite3


def identity(path):
    value = str(path).replace("\\", "/")
    return value.casefold() if value.startswith("//") or value[1:2] == ":" else value


def mapping(rows):
    paths = {}
    ids = {}
    for tid, path in rows:
        key = identity(path)
        tid = int(tid)
        if not key or tid < 0 or tid >= 2**63 or paths.setdefault(key, tid) != tid or ids.setdefault(tid, key) != key:
            raise ValueError(f"Конфликт постоянных ID библиотеки: {tid}, {path}")
    return paths


def known_tracks(conn):
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ("track_registry", "tracks"):
        if table in tables:
            yield from conn.execute(f"SELECT id, path FROM {table}")


def previous(db_path):
    if not db_path.exists():
        return []
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        return list(known_tracks(conn))
    finally:
        conn.close()


def fingerprints(rows):
    result = {}
    for row in rows:
        key = [identity(row["path"]), row.get("size", ""), row.get("mtime_ns", "")]
        result[int(row["id"])] = hashlib.sha256(json.dumps(key).encode()).hexdigest()
    return result


def verify_chunk(data, expected, allow_legacy=False):
    ids, vectors = data["ids"], data["embeddings"]
    if ids.ndim != 1 or ids.dtype.kind not in "iu" or vectors.ndim != 2 or len(ids) != len(vectors):
        raise ValueError("Повреждённый чанк")
    try:
        keys = [expected[int(tid)] for tid in ids]
    except KeyError as exc:
        raise ValueError(f"В манифесте нет трека {exc.args[0]}") from exc
    if "fingerprints" not in data:
        if allow_legacy:
            return
        raise ValueError("В старом чанке нет контрольных данных. Пересчитайте его или проверьте вручную.")
    if data["fingerprints"].tolist() != keys:
        raise ValueError("Файлы чанка не совпадают с манифестом")
