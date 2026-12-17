"""Metadata access abstraction, currently wrapping the SQLite tracks.db.

Endpoints that need artist/album/song metadata go through ``TrackCatalogProvider``
so a future federated catalog (mixing local results with a distributed inverted
index) can be swapped in without touching the Subsonic endpoints.
"""

from __future__ import annotations

import base64
import sqlite3
from abc import ABC, abstractmethod
from collections import defaultdict
from pathlib import Path
from typing import Any

from ..config import settings
from ..models.track import TrackMetadata


def _b64(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii").rstrip("=")


def _unb64(s: str) -> str:
    # Ids come from clients and may be malformed (double prefix, truncation,
    # wrong alphabet). Never let a bad id crash the endpoint.
    try:
        pad = "=" * (-len(s) % 4)
        return base64.urlsafe_b64decode((s + pad).encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def _folder_key(path: str) -> str:
    # Normalize to forward slashes and lowercase for stable album keys.
    return str(Path(path).parent).replace("\\", "/").lower()


def _folder_name(path: str) -> str:
    return Path(path).parent.name or str(Path(path).parent)


class TrackCatalogProvider(ABC):
    @abstractmethod
    async def get_by_id(self, track_id: int | str) -> TrackMetadata | None: ...

    @abstractmethod
    async def search(
        self,
        query: str,
        artist_count: int = 20,
        album_count: int = 20,
        song_count: int = 20,
    ) -> tuple[list[str], list[dict], list[TrackMetadata]]: ...

    @abstractmethod
    async def list_artists(self) -> list[tuple[str, str, int]]: ...

    @abstractmethod
    async def albums_by_artist(self, artist_id: str) -> list[dict]: ...

    @abstractmethod
    async def get_album(self, album_id: str) -> dict | None: ...

    @abstractmethod
    async def songs_in_album(self, album_id: str) -> list[TrackMetadata]: ...

    @abstractmethod
    async def list_albums(self, list_type: str, size: int, offset: int) -> list[dict]: ...

    @abstractmethod
    async def random_songs(self, size: int) -> list[TrackMetadata]: ...

    @abstractmethod
    async def genres(self) -> list[tuple[str, int, int]]: ...

    @abstractmethod
    async def resolve_path(self, track_id: int | str) -> str | None: ...

    @abstractmethod
    async def count(self) -> int: ...


class SqliteCatalogProvider(TrackCatalogProvider):
    """Reads tracks.db and builds an in-memory folder/artist index once.

    Only 1-2k rows are expected, so loading the catalog into memory at startup
    keeps navigation queries simple and fast while staying in pure SQL for the
    underlying data.
    """

    def __init__(self, db_path=None):
        self._db = str(db_path or settings.db_path)
        self._tracks: list[TrackMetadata] = []
        self._by_id: dict[int, TrackMetadata] = {}
        self._track_by_folder: dict[str, list[TrackMetadata]] = defaultdict(list)
        self._artists: dict[str, dict[str, set]] = defaultdict(lambda: {"folders": set()})
        self._album_dicts: dict[str, dict] = {}  # folder_key -> album dict
        self._loaded = False

    # -- loading ---------------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._db)
        conn.row_factory = sqlite3.Row
        conn.create_function(
            "py_lower",
            1,
            lambda s: s.casefold() if isinstance(s, str) else s,
            deterministic=True,
        )
        return conn

    def _load(self) -> None:
        if self._loaded:
            return
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM tracks ORDER BY id").fetchall()
        for row in rows:
            path = row["path"] or ""
            tr = TrackMetadata(
                track_id=int(row["id"]),
                title=row["title"] or Path(path).stem,
                artist=row["artist"] or "Неизвестный исполнитель",
                path=path,
                duration=float(row["duration"] or 0.0),
                has_embedding=bool(row["has_embedding"]),
                availability="local",
                album=_folder_name(path) if path else None,
            )
            self._tracks.append(tr)
            self._by_id[tr.track_id] = tr
            if path:
                key = _folder_key(path)
                self._track_by_folder[key].append(tr)
                artist_l = (tr.artist or "").casefold()
                if artist_l:
                    self._artists[artist_l]["folders"].add(key)
        # build album dicts
        for key, tracks in self._track_by_folder.items():
            name = Path(tracks[0].path).parent.name or key
            artist = tracks[0].artist or ""
            self._album_dicts[key] = {
                "id": "al-" + _b64(key),
                "name": name,
                "artist": artist,
                "artistId": self.artist_id(artist),
                "coverArt": "al-" + _b64(key),
                "created": "1970-01-01T00:00:00",
                "songCount": len(tracks),
                "duration": int(sum(t.duration for t in tracks)),
                "folder_key": key,
            }
        self._loaded = True

    @staticmethod
    def artist_id(name: str) -> str:
        return "ar-" + _b64(name or "")

    @staticmethod
    def album_id(path: str) -> str:
        return "al-" + _b64(_folder_key(path))

    @staticmethod
    def _decode_name(prefix: str, value: str) -> str:
        # Some clients (SubStreamer) re-prefix ids they received from us and
        # send e.g. "al-al-<b64>" to getCoverArt. Strip every repeated prefix.
        if not value.startswith(prefix):
            return ""
        while value.startswith(prefix):
            value = value[len(prefix):]
        return _unb64(value)

    # -- catalog API ------------------------------------------------------------
    async def resolve_path(self, track_id: int) -> str | None:
        self._load()
        tr = self._by_id.get(track_id)
        return tr.path if tr else None

    async def get_by_id(self, track_id: int) -> TrackMetadata | None:
        self._load()
        return self._by_id.get(track_id)

    async def count(self) -> int:
        self._load()
        return len(self._tracks)

    async def search(
        self,
        query: str,
        artist_count: int = 20,
        album_count: int = 20,
        song_count: int = 20,
    ) -> tuple[list[str], list[dict], list[TrackMetadata]]:
        self._load()
        q = (query or "").strip().casefold()
        if not q:
            return [], [], []

        artists: dict[str, int] = {}
        songs: list[TrackMetadata] = []
        album_seen: set[str] = set()

        for tr in self._tracks:
            artist_l = (tr.artist or "").casefold()
            title_l = (tr.title or "").casefold()
            folder_l = _folder_key(tr.path) if tr.path else ""
            hit_artist = q in artist_l
            hit_song = q in title_l
            hit_album = q in folder_l

            if hit_artist and tr.artist not in artists:
                artists[tr.artist] = 0
            if (hit_song or hit_artist) and len(songs) < song_count:
                songs.append(tr)
            if (hit_album or hit_artist) and tr.path:
                key = _folder_key(tr.path)
                if key not in album_seen and len(album_seen) < album_count:
                    album_seen.add(key)
                    artists[tr.artist] = artists.get(tr.artist, 0) + 1

        art_names = [a for a, _ in sorted(artists.items(), key=lambda x: x[0].casefold())[:artist_count]]
        albums = [self._album_dicts[k].copy() for k in sorted(album_seen)[:album_count]]
        return art_names, albums, songs[:song_count]

    async def list_artists(self) -> list[tuple[str, str, int]]:
        self._load()
        out = []
        for artist_l, info in self._artists.items():
            # find the display name from any track
            name = None
            for tr in self._tracks:
                if (tr.artist or "").casefold() == artist_l:
                    name = tr.artist
                    break
            out.append((name, self.artist_id(name), len(info["folders"])))
        out.sort(key=lambda x: x[0].casefold())
        return out

    async def albums_by_artist(self, artist_id: str) -> list[dict]:
        self._load()
        name = self._decode_name("ar-", artist_id)
        if not name:
            return []
        key_l = name.casefold()
        folder_keys = self._artists.get(key_l, {}).get("folders", set())
        return [self._album_dicts[k].copy() for k in sorted(folder_keys)]

    async def get_album(self, album_id: str) -> dict | None:
        self._load()
        key = self._decode_name("al-", album_id)
        if not key:
            return None
        d = self._album_dicts.get(key)
        return d.copy() if d else None

    async def songs_in_album(self, album_id: str) -> list[TrackMetadata]:
        self._load()
        key = self._decode_name("al-", album_id)
        if not key:
            return []
        tracks = self._track_by_folder.get(key, [])
        return sorted(tracks, key=lambda t: t.track_id)

    async def list_albums(self, list_type: str, size: int, offset: int) -> list[dict]:
        self._load()
        keys = list(self._album_dicts)
        if list_type == "alphabeticalByName":
            keys = sorted(keys, key=lambda k: self._album_dicts[k]["name"].casefold())
        elif list_type == "alphabeticalByArtist":
            keys = sorted(keys, key=lambda k: (self._album_dicts[k]["artist"].casefold(), self._album_dicts[k]["name"].casefold()))
        elif list_type == "newest":
            keys = sorted(keys, reverse=True, key=lambda k: max(t.track_id for t in self._track_by_folder[k]))
        elif list_type == "random":
            import random

            keys = random.sample(keys, min(size, len(keys)))
        elif list_type in ("frequent", "recent", "starred"):
            # Rely on play_history / starred sets
            sel = self._listened_album_keys(list_type)
            keys = [k for k in sel if k in self._album_dicts]
            if list_type == "frequent":
                keys = keys  # order set by count desc
            keys = sorted(keys)
        else:
            return []
        selected = keys[offset: offset + size]
        return [self._album_dicts[k].copy() for k in selected]

    def _listened_album_keys(self, kind: str) -> list[str]:
        self._load()
        with self._connect() as conn:
            if kind == "frequent":
                rows = conn.execute(
                    """
                    SELECT t.path, COUNT(ph.id) c FROM tracks t
                    JOIN user_scrobbles ph ON ph.track_id = t.id
                    GROUP BY t.path ORDER BY c DESC
                    """
                ).fetchall()
                return [_folder_key(r["path"]) for r in rows if r["path"]]
            elif kind == "recent":
                rows = conn.execute(
                    """
                    SELECT t.path FROM tracks t
                    JOIN user_scrobbles ph ON ph.track_id = t.id
                    GROUP BY t.path ORDER BY MAX(ph.timestamp) DESC
                    """
                ).fetchall()
                return [_folder_key(r["path"]) for r in rows if r["path"]]
            elif kind == "starred":
                rows = conn.execute(
                    """
                    SELECT DISTINCT t.path FROM tracks t
                    JOIN user_starred s ON s.track_id = t.id
                    """
                ).fetchall()
                return [_folder_key(r["path"]) for r in rows if r["path"]]
        return []

    async def _starred_albums(self, size: int, offset: int) -> list[dict]:
        return []

    async def random_songs(self, size: int) -> list[TrackMetadata]:
        self._load()
        import random

        return random.sample(self._tracks, min(size, len(self._tracks)))

    async def genres(self) -> list[tuple[str, int, int]]:
        # No genre tag is stored in the manifest today; return nothing.
        return []


def net_album_key(artist: str, album: str) -> str:
    """Stable album key for network tracks (matches _folder_key of their path)."""
    return "net/" + (artist or "").casefold() + "/" + (album or "Без альбома").casefold()


class P2PCatalogProvider(TrackCatalogProvider):
    """Merges the local SQLite catalog with the network manifest store.

    Network tracks are keyed by their torrent infohash (string ids) and carry
    availability="remote"; local tracks keep their SQLite int ids and
    availability="local". Network tracks are grouped into virtual albums keyed
    by ``net/<artist>/<album>`` so ID3 navigation works without a filesystem.
    """

    def __init__(self, db_path=None, store=None, cache=None):
        self._local = SqliteCatalogProvider(db_path=db_path)
        self._store = store  # app.p2p.sync.NetworkTrackStore
        self._cache = cache  # app.p2p.cache_index.CacheIndex
        self._index_sig: tuple | None = None
        self._net_tracks: list[TrackMetadata] = []
        self._net_by_id: dict[str, TrackMetadata] = {}
        self._net_albums: dict[str, dict] = {}       # album key -> album dict
        self._net_album_tracks: dict[str, list[TrackMetadata]] = {}
        self._net_artists: dict[str, dict] = {}      # artist casefold -> {"name", "albums"}

    # -- network index ------------------------------------------------------------

    def _ensure_index(self) -> None:
        if self._store is None:
            self._net_tracks = []
            return
        sig = (len(self._store), tuple(sorted(self._store.infohashes())))
        if sig == self._index_sig:
            return
        self._index_sig = sig

        self._net_tracks = []
        self._net_by_id = {}
        self._net_albums = {}
        self._net_album_tracks = defaultdict(list)
        self._net_artists = defaultdict(lambda: {"name": "", "albums": set()})

        for rec in self._store.all():
            ih = rec["infohash"]
            artist = rec["artist"] or "Неизвестный исполнитель"
            album_disp = rec["album"] or "Без альбома"
            filename = rec["filename"] or (ih + ".mp3")
            key = net_album_key(rec["artist"], rec["album"])
            tr = TrackMetadata(
                track_id=ih,
                title=rec["title"] or filename,
                artist=artist,
                path=f"{key}/{filename}",
                duration=float(rec["duration"] or 0.0),
                has_embedding=False,
                availability="remote",
                file_size=int(rec["size"] or 0),
                album=album_disp,
            )
            self._net_tracks.append(tr)
            self._net_by_id[ih] = tr
            if key not in self._net_albums:
                self._net_albums[key] = {
                    "id": "al-" + _b64(key),
                    "name": album_disp,
                    "artist": artist,
                    "artistId": SqliteCatalogProvider.artist_id(artist),
                    "coverArt": "al-" + _b64(key),
                    "created": "1970-01-01T00:00:00",
                    "songCount": 0,
                    "duration": 0,
                    "folder_key": key,
                }
            album = self._net_albums[key]
            album["songCount"] += 1
            album["duration"] += int(tr.duration or 0)
            self._net_album_tracks[key].append(tr)
            artist_cf = artist.casefold()
            self._net_artists[artist_cf]["name"] = artist
            self._net_artists[artist_cf]["albums"].add(key)

    # -- catalog API -----------------------------------------------------------------

    async def resolve_path(self, track_id: int | str) -> str | None:
        if isinstance(track_id, str):
            cached = self._cache.get(track_id) if self._cache is not None else None
            return str(cached) if cached else None
        return await self._local.resolve_path(track_id)

    async def get_by_id(self, track_id: int | str) -> TrackMetadata | None:
        if isinstance(track_id, str):
            self._ensure_index()
            return self._net_by_id.get(track_id.lower())
        return await self._local.get_by_id(track_id)

    async def count(self) -> int:
        self._ensure_index()
        return await self._local.count() + len(self._net_tracks)

    async def search(
        self,
        query: str,
        artist_count: int = 20,
        album_count: int = 20,
        song_count: int = 20,
    ) -> tuple[list[str], list[dict], list[TrackMetadata]]:
        art_names, albums, songs = await self._local.search(query, artist_count, album_count, song_count)
        self._ensure_index()
        q = (query or "").strip().casefold()
        if not q:
            return art_names, albums, songs

        # merge network hits behind the local ones
        artists: dict[str, str] = {n.casefold(): n for n in art_names}
        albums_by_id = {a["id"]: a for a in albums}
        songs_by_id = {str(t.track_id): t for t in songs}

        for tr in self._net_tracks:
            artist_l = (tr.artist or "").casefold()
            title_l = (tr.title or "").casefold()
            album_l = net_album_key(tr.artist, tr.album or "")
            hit_artist = q in artist_l
            hit_song = q in title_l
            hit_album = q in album_l
            if hit_artist:
                artists.setdefault(artist_l, tr.artist)
            if (hit_song or hit_artist) and str(tr.track_id) not in songs_by_id:
                songs_by_id[str(tr.track_id)] = tr
            if hit_album or hit_artist:
                key = _folder_key(tr.path)
                album_dict = self._net_albums.get(key)
                if album_dict and album_dict["id"] not in albums_by_id:
                    albums_by_id[album_dict["id"]] = dict(album_dict)

        merged_artists = sorted(artists.values(), key=lambda n: n.casefold())[:artist_count]
        merged_albums = list(albums_by_id.values())[:album_count]
        merged_songs = list(songs_by_id.values())[:song_count]
        return merged_artists, merged_albums, merged_songs

    async def list_artists(self) -> list[tuple[str, str, int]]:
        self._ensure_index()
        self._local._load()
        combined: dict[str, tuple[str, set]] = {}
        for artist_cf, info in self._local._artists.items():
            folders = set(info.get("folders") or ())
            name = None
            for tr in self._local._tracks:
                if (tr.artist or "").casefold() == artist_cf:
                    name = tr.artist
                    break
            combined[artist_cf] = (name or artist_cf, folders)
        for artist_cf, info in self._net_artists.items():
            if artist_cf in combined:
                name, folders = combined[artist_cf]
                combined[artist_cf] = (name, folders | set(info["albums"]))
            else:
                combined[artist_cf] = (info["name"], set(info["albums"]))
        out = []
        for artist_cf, (name, keys) in combined.items():
            out.append((name, SqliteCatalogProvider.artist_id(name), len(keys)))
        out.sort(key=lambda x: x[0].casefold())
        return out

    async def albums_by_artist(self, artist_id: str) -> list[dict]:
        self._ensure_index()
        self._local._load()
        name = self._local._decode_name("ar-", artist_id)
        if not name:
            return []
        artist_cf = name.casefold()
        out: dict[str, dict] = {}
        for key in self._local._artists.get(artist_cf, {}).get("folders", set()):
            d = self._local._album_dicts.get(key)
            if d:
                out[d["id"]] = d.copy()
        for key in self._net_artists.get(artist_cf, {}).get("albums", set()):
            d = self._net_albums.get(key)
            if d:
                out[d["id"]] = d.copy()
        return sorted(out.values(), key=lambda a: str(a.get("name", "")).casefold())

    async def get_album(self, album_id: str) -> dict | None:
        self._ensure_index()
        self._local._load()
        key = self._local._decode_name("al-", album_id)
        if not key:
            return None
        d = self._local._album_dicts.get(key)
        if d:
            return d.copy()
        d = self._net_albums.get(key)
        return d.copy() if d else None

    async def songs_in_album(self, album_id: str) -> list[TrackMetadata]:
        self._ensure_index()
        self._local._load()
        key = self._local._decode_name("al-", album_id)
        if not key:
            return []
        if key in self._net_albums:
            return sorted(self._net_album_tracks.get(key, []), key=lambda t: (t.title or "").casefold())
        tracks = self._local._track_by_folder.get(key, [])
        return sorted(tracks, key=lambda t: t.track_id)

    async def list_albums(self, list_type: str, size: int, offset: int) -> list[dict]:
        self._ensure_index()
        self._local._load()
        if list_type in ("frequent", "recent", "starred"):
            # based on local user play/star data only
            return await self._local.list_albums(list_type, size, offset)
        if list_type == "newest":
            local_sorted = await self._local.list_albums("newest", 999999, 0)
            out: dict[str, dict] = {a["id"]: a for a in local_sorted}
            for d in self._net_albums.values():
                out.setdefault(d["id"], d.copy())
            return list(out.values())[offset: offset + size]
        # merged dicts for the remaining types
        albums: dict[str, dict] = {}
        for d in self._local._album_dicts.values():
            albums[d["id"]] = d
        for d in self._net_albums.values():
            albums.setdefault(d["id"], d)
        if list_type == "alphabeticalByName":
            keys = sorted(albums, key=lambda k: albums[k]["name"].casefold())
        elif list_type == "alphabeticalByArtist":
            keys = sorted(
                albums,
                key=lambda k: (albums[k]["artist"].casefold(), albums[k]["name"].casefold()),
            )
        elif list_type == "random":
            import random

            all_keys = list(albums)
            keys = random.sample(all_keys, min(size, len(all_keys)))
            return [albums[k].copy() for k in keys]
        else:
            return []
        selected = keys[offset: offset + size]
        return [albums[k].copy() for k in selected]

    async def random_songs(self, size: int) -> list[TrackMetadata]:
        self._ensure_index()
        self._local._load()
        import random

        combined = list(self._local._tracks) + list(self._net_tracks)
        return random.sample(combined, min(size, len(combined)))

    async def genres(self) -> list[tuple[str, int, int]]:
        return []
