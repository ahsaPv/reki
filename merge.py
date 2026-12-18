"""
Собирает .npz чанки с разных машин в единую embeddings.npy + ids.npy,
и строит tracks.db (SQLite) с метаданными из манифеста.

Пример:
    python merge.py --manifest ../data/manifest.csv \
        --chunks ../data/chunk_pc.npz ../data/chunk_server.npz \
        --out-dir ../data
"""

import argparse
import csv
import sqlite3
import shutil
from tempfile import TemporaryDirectory
from app.library_index import fingerprints, known_tracks, mapping, verify_chunk
from pathlib import Path



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--chunks", nargs="+")
    mode.add_argument("--lite", action="store_true", help="Build just the SQLite catalog")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--allow-legacy-chunks", action="store_true",
                    help="Разрешить вручную проверенные старые чанки без отпечатков")
    args = ap.parse_args()
    with open(args.manifest, encoding="utf-8-sig", newline="") as src:
        rows = list(csv.DictReader(src))
    expected = fingerprints(rows)
    if not rows or len(expected) != len(rows):
        ap.error("Пустой манифест или повторяющиеся ID")

    if args.lite:
        ids = id_set = set()
    else:
        import numpy as np
        all_ids, all_embeddings = [], []
        for chunk_path in args.chunks:
            with np.load(chunk_path) as data:
                verify_chunk(data, expected, args.allow_legacy_chunks)
                all_ids.append(data["ids"])
                all_embeddings.append(data["embeddings"])

        ids = np.concatenate(all_ids)
        embeddings = np.concatenate(all_embeddings)

        order = np.argsort(ids)
        ids = ids[order]
        embeddings = embeddings[order]

        id_set = set(ids.tolist())
        if not len(ids) or len(ids) != len(id_set):
            ap.error("Пустой индекс или дубли ID в чанках")
        if not np.isfinite(embeddings).all() or not (np.linalg.norm(embeddings, axis=1) > 0).all():
            ap.error("Некорректные эмбеддинги")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    records = [(int(r["id"]), r["path"], r["artist"], r["title"], float(r["duration"]),
                int(int(r["id"]) in id_set)) for r in rows]
    with TemporaryDirectory(dir=out_dir) as stage:
        tmp = Path(stage)
        publish_files = []
        if not args.lite:
            publish_files = ["embeddings.npy", "ids.npy"]
            np.save(tmp / "embeddings.npy", embeddings)
            np.save(tmp / "ids.npy", ids)
        conn = sqlite3.connect(out_dir / "tracks.db")
        replaced = []
        try:
            conn.execute("BEGIN IMMEDIATE")
            known = list(known_tracks(conn))
            registry = mapping(known + [(r[0], r[1]) for r in records])
            conn.execute("CREATE TABLE IF NOT EXISTS track_registry (id INTEGER PRIMARY KEY, path TEXT UNIQUE)")
            conn.executemany("INSERT OR IGNORE INTO track_registry VALUES (?, ?)",
                             [(tid, path) for path, tid in registry.items()])
            conn.execute("""CREATE TABLE IF NOT EXISTS tracks (
                id INTEGER PRIMARY KEY, path TEXT, artist TEXT, title TEXT,
                duration REAL, has_embedding INTEGER DEFAULT 0)""")
            conn.execute("DELETE FROM tracks")
            conn.executemany("""INSERT INTO tracks (id, path, artist, title, duration, has_embedding)
                                VALUES (?, ?, ?, ?, ?, ?)""", records)
            for name in publish_files:
                dest = out_dir / name
                backup = tmp / (name + ".bak")
                if dest.exists():
                    shutil.copyfile(dest, backup)
                (tmp / name).replace(dest)
                replaced.append((dest, backup))
            conn.commit()
        except BaseException:
            conn.rollback()
            for dest, backup in reversed(replaced):
                if backup.exists():
                    backup.replace(dest)
                else:
                    dest.unlink(missing_ok=True)
            raise
        finally:
            conn.close()

    print(f"Готово: {len(ids)} эмбеддингов, {len(rows)} треков в манифесте -> {out_dir}")
    missing = len(rows) - len(ids)
    if missing and not args.lite:
        print(f"[info] {missing} треков без эмбеддинга (ещё не обработаны или упали с ошибкой)")


if __name__ == "__main__":
    main()
