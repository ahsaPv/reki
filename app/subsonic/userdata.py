"""User-data persistence in SQLite: playlists, starred, ratings, scrobbles.

All tables include a ``user`` column keyed on the authenticated username so a
future multi-user deployment works without schema changes.
"""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timezone

from ..config import settings


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def _init():
    conn = sqlite3.connect(settings.db_path)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_starred (
            user TEXT NOT NULL,
            track_id INTEGER NOT NULL,
            created_at DATETIME,
            PRIMARY KEY(user, track_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_ratings (
            user TEXT NOT NULL,
            kind TEXT NOT NULL,           -- 'track' | 'album' | 'artist'
            target TEXT NOT NULL,          -- id
            rating INTEGER NOT NULL,
            PRIMARY KEY(user, kind, target)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS user_scrobbles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user TEXT NOT NULL,
            track_id INTEGER NOT NULL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    conn.commit()
    conn.close()


_init()


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.db_path)
    conn.row_factory = sqlite3.Row
    return conn


# ---- starred ---------------------------------------------------------------
def starred_ids(user: str) -> set[int]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT track_id FROM user_starred WHERE user = ?", (user,)
        ).fetchall()
    return {r["track_id"] for r in rows}


def is_starred(user: str, track_id: int) -> bool:
    return track_id in starred_ids(user)


def star(user: str, track_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO user_starred (user, track_id, created_at) VALUES (?, ?, ?)",
            (user, track_id, _now()),
        )
        conn.commit()


def unstar(user: str, track_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM user_starred WHERE user = ? AND track_id = ?", (user, track_id))
        conn.commit()


# ---- ratings ---------------------------------------------------------------
def set_rating(user: str, kind: str, target: str, rating: int) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO user_ratings (user, kind, target, rating) VALUES (?, ?, ?, ?)
            ON CONFLICT(user, kind, target) DO UPDATE SET rating = excluded.rating
            """,
            (user, kind, target, rating),
        )
        conn.commit()


def get_rating(user: str, kind: str, target: str) -> int | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT rating FROM user_ratings WHERE user = ? AND kind = ? AND target = ?",
            (user, kind, target),
        ).fetchone()
    return row["rating"] if row else None


# ---- scrobble --------------------------------------------------------------
def record_scrobble(user: str, track_id: int) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO user_scrobbles (user, track_id) VALUES (?, ?)", (user, track_id)
        )
        conn.commit()


# ---- playlists --------------------------------------------------------------
def list_playlists(user: str) -> list[dict]:
    """Return playlist headers (id, name, created). Durations/counts are
    aggregated by the caller via the catalog so this module never touches the
    tracks table (metadata access stays inside the provider layer)."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT p.id, p.name, p.created_at
            FROM playlists p
            GROUP BY p.id
            ORDER BY p.name COLLATE NOCASE
            """
        ).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        d["track_ids"] = _playlist_track_ids(r["id"])
        out.append(d)
    return out


def _playlist_track_ids(playlist_id: int) -> list[int]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT track_id FROM playlist_tracks WHERE playlist_id = ? ORDER BY position",
            (playlist_id,),
        ).fetchall()
    return [r["track_id"] for r in rows]


def get_playlist(playlist_id: int) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, name, created_at FROM playlists WHERE id = ?",
            (playlist_id,),
        ).fetchone()
    if not row:
        return None
    d = dict(row)
    d["track_ids"] = _playlist_track_ids(playlist_id)
    return d


def create_playlist(user: str, name: str) -> int:
    with _connect() as conn:
        uname_id = conn.execute(
            "SELECT id FROM app_users WHERE username = ?", (user,)
        ).fetchone()
        uid = uname_id[0] if uname_id else None
        cur = conn.execute(
            "INSERT INTO playlists (name, user_id) VALUES (?, ?)", (name, uid)
        )
        conn.commit()
        return int(cur.lastrowid)


def delete_playlist(playlist_id: int) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.commit()


def set_playlist_songs(playlist_id: int, track_ids: list[int]) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM playlist_tracks WHERE playlist_id = ?", (playlist_id,))
        conn.executemany(
            "INSERT INTO playlist_tracks (playlist_id, track_id, position) VALUES (?, ?, ?)",
            [(playlist_id, tid, i) for i, tid in enumerate(track_ids, start=1)],
        )
        conn.commit()
