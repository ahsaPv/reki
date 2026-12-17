"""
Сканирует папку с музыкой (например, смонтированную SMB-шару) и строит
manifest.csv — единый список треков с id, путём и метаданными.

Манифест — это "источник правды" о порядке треков. Все последующие шаги
(извлечение эмбеддингов на разных машинах, мердж) ссылаются на треки
по их id из манифеста, а не по пути, поэтому неважно, кто и в каком
порядке их обрабатывает.

Запускать один раз (и повторно — при добавлении новой музыки).

Пример:
    python scan_library.py --root /mnt/music --out ../data/manifest.csv
"""

import argparse
import csv
import tempfile
from app.library_index import identity, mapping, previous
from pathlib import Path

from mutagen import File as MutagenFile

AUDIO_EXTS = {".mp3", ".flac", ".ogg", ".m4a", ".wav", ".opus"}


def read_tags(path: Path):
    artist, title, duration = "", path.stem, 0.0
    try:
        f = MutagenFile(path, easy=True)
        if f is not None:
            if f.tags:
                artist = (f.tags.get("artist") or [""])[0]
                title = (f.tags.get("title") or [title])[0]
            if f.info is not None:
                duration = float(getattr(f.info, "length", 0.0))
    except Exception as e:
        print(f"[warn] не смог прочитать теги {path}: {e}")
    return artist, title, duration


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="Корень библиотеки (SMB-путь/точка монтирования)")
    ap.add_argument("--out", default="../data/manifest.csv")
    args = ap.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        ap.error("Папка библиотеки недоступна")
    out_path = Path(args.out)
    known = previous(out_path.with_name("tracks.db"))
    if out_path.exists():
        with out_path.open(encoding="utf-8-sig", newline="") as src:
            known.extend((int(row["id"]), row["path"]) for row in csv.DictReader(src))
    assigned = mapping(known)
    next_id = max(assigned.values(), default=-1) + 1
    rows = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() in AUDIO_EXTS and path.is_file():
            key = identity(path)
            if key not in assigned:
                assigned[key] = next_id
                next_id += 1
            stat = path.stat()
            artist, title, duration = read_tags(path)
            rows.append({
                "id": assigned[key],
                "size": stat.st_size,
                "mtime_ns": stat.st_mtime_ns,
                "path": str(path),
                "artist": artist,
                "title": title,
                "duration": duration,
            })
            if len(rows) % 500 == 0:
                print(f"...обработано {len(rows)}")

    if not rows:
        ap.error("Нет аудиофайлов, манифест сохранён без изменений")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=out_path.parent, delete=False, newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "path", "artist", "title", "duration", "size", "mtime_ns"])
        writer.writeheader()
        writer.writerows(rows)
    Path(f.name).replace(out_path)

    print(f"Готово: {len(rows)} треков -> {out_path}")


if __name__ == "__main__":
    main()
