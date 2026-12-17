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
from pathlib import Path

import numpy as np


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--chunks", nargs="+", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    all_ids, all_embeddings = [], []
    for chunk_path in args.chunks:
        data = np.load(chunk_path)
        all_ids.append(data["ids"])
        all_embeddings.append(data["embeddings"])

    ids = np.concatenate(all_ids)
    embeddings = np.concatenate(all_embeddings)

    order = np.argsort(ids)
    ids = ids[order]
    embeddings = embeddings[order]

    dupes = len(ids) - len(set(ids.tolist()))
    if dupes:
        print(f"[warn] найдено {dupes} дублирующихся id — проверь, не пересекались ли чанки")

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    np.save(out_dir / "embeddings.npy", embeddings)
    np.save(out_dir / "ids.npy", ids)

    # metadata -> sqlite
    with open(args.manifest, encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    db_path = out_dir / "tracks.db"
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE IF EXISTS tracks")
    conn.execute("""
        CREATE TABLE tracks (
            id INTEGER PRIMARY KEY,
            path TEXT,
            artist TEXT,
            title TEXT,
            duration REAL,
            has_embedding INTEGER DEFAULT 0
        )
    """)
    id_set = set(ids.tolist())
    conn.executemany(
        "INSERT INTO tracks (id, path, artist, title, duration, has_embedding) VALUES (?, ?, ?, ?, ?, ?)",
        [(int(r["id"]), r["path"], r["artist"], r["title"], float(r["duration"]), int(int(r["id"]) in id_set))
         for r in rows],
    )
    conn.commit()
    conn.close()

    print(f"Готово: {len(ids)} эмбеддингов, {len(rows)} треков в манифесте -> {out_dir}")
    missing = len(rows) - len(ids)
    if missing:
        print(f"[info] {missing} треков без эмбеддинга (ещё не обработаны или упали с ошибкой)")


if __name__ == "__main__":
    main()
