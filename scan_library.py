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
    rows = []
    for path in sorted(root.rglob("*")):
        if path.suffix.lower() in AUDIO_EXTS:
            artist, title, duration = read_tags(path)
            rows.append({
                "id": len(rows),
                "path": str(path),
                "artist": artist,
                "title": title,
                "duration": duration,
            })
            if len(rows) % 500 == 0:
                print(f"...обработано {len(rows)}")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["id", "path", "artist", "title", "duration"])
        writer.writeheader()
        writer.writerows(rows)

    print(f"Готово: {len(rows)} треков -> {out_path}")


if __name__ == "__main__":
    main()
