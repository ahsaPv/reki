"""Build a read-only SQLite catalog for the SMB music share, lyrics-ready.

The default ``data/tracks.db`` points to the recommend library (``F:\\music``),
so the Subsonic server cannot serve lyrics from the share
``\\\\192.168.1.104\\media\\music`` where thousands of ``.lrc`` files live.

This script walks the share **read-only** (it never deletes or modifies the
share) and writes a separate ``tracks.db`` whose ``path`` values point at the
share, so the lyrics endpoints resolve sidecar ``.lrc`` files. Pointing
``REKI_DB_PATH`` at this DB switches the server to the share library.

Usage:
    python scan_share_lyrics.py --root \\\\192.168.1.104\\media\\music \
        --out data/tracks-share.db

    $env:REKI_DB_PATH = "data\\tracks-share.db"
    venv\\Scripts\\python.exe -m uvicorn api:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from pathlib import Path

AUDIO_EXT = {".mp3", ".flac", ".m4a", ".ogg", ".opus", ".wav", ".aac"}


def artist_for_folder(folder_name: str) -> str:
    # Folders are laid out as <artist>/<album>/<track>.  Use the top-level
    # artist folder name when there is one, else the album folder.
    return folder_name


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", required=True, help="SMB music share root")
    parser.add_argument(
        "--out", default="data/tracks-share.db", help="Output sqlite path"
    )
    parser.add_argument(
        "--include-no-lrc",
        action="store_true",
        help="Also index audio files without a matching .lrc (default: only tracks that have lyrics)",
    )
    args = parser.parse_args()

    root = Path(args.root)
    if not root.is_dir():
        sys.exit(f"Share root not accessible: {root}")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)

    if out.exists():
        out.unlink()

    conn = sqlite3.connect(out)
    conn.execute(
        """
        CREATE TABLE tracks (
            id INTEGER PRIMARY KEY,
            path TEXT,
            artist TEXT,
            title TEXT,
            duration REAL,
            has_embedding INTEGER DEFAULT 0
        )
        """
    )
    conn.execute("CREATE INDEX idx_tracks_path ON tracks(path)")

    audio_ext = tuple(sorted(AUDIO_EXT))
    indexed = 0
    skipped = 0
    for dirpath, dirnames, filenames in os.walk(root):
        # Skip internal cache dirs but never modify anything.
        dirnames[:] = [d for d in dirnames if d.lower() != "cover-cache"]
        lrc_stems = {
            Path(n).stem.casefold()
            for n in filenames
            if n.lower().endswith(".lrc")
        }
        artist = artist_for_folder(Path(dirpath).parent.name or "Unknown")
        for name in sorted(filenames):
            ext = Path(name).suffix.lower()
            if ext not in audio_ext:
                continue
            stem = Path(name).stem.casefold()
            if not args.include_no_lrc and stem not in lrc_stems:
                skipped += 1
                continue
            path = str(Path(dirpath) / name)
            conn.execute(
                "INSERT INTO tracks (path, artist, title, duration, has_embedding) VALUES (?,?,?,?,0)",
                (path, artist, Path(name).stem, 0.0),
            )
            indexed += 1

    conn.commit()
    conn.close()
    print(f"Indexed {indexed} tracks (skipped {skipped} without matching .lrc)")
    print(f"DB written: {out}")
    print(
        "To use it:  set REKI_DB_PATH=<out>  then start uvicorn api:app"
    )


if __name__ == "__main__":
    main()
