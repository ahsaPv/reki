"""Index of the P2P download cache.

Layout of the cache dir::

    <cache>/_dl/<infohash>/<original filename>   downloaded data (kept for seeding)
    <cache>/<infohash><ext>                      hardlink to the data (convenience path)
    <cache>/index.json                           infohash -> {"filename", "ext"}

``_dl/<infohash>/`` keeps the file at its torrent-relative path so the
libtorrent handle can keep seeding it, and it is also what endpoints read
from: the root hardlink shares the same bytes. There is deliberately no
copy fallback, because copying a still-running download freezes the served
file at whatever size it had at that moment.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


class CacheIndex:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self._path = self.cache_dir / "index.json"
        self._items: dict[str, dict] = {}
        self._load()

    # -- persistence -------------------------------------------------------------

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text("utf-8"))
            if isinstance(data, dict):
                self._items = {str(k).lower(): dict(v) for k, v in data.items()}
        except Exception:
            self._items = {}

    def _save(self) -> None:
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(self._items, ensure_ascii=False), "utf-8")
        except Exception:
            pass

    # -- lookups -------------------------------------------------------------------

    def dl_dir(self, infohash: str) -> Path:
        return self.cache_dir / "_dl" / infohash.lower()

    def payload_path(self, infohash: str) -> Path | None:
        """The actual downloaded data file inside the download dir.

        Does not trust the stored filename: it is written from libtorrent's
        ``file_path`` and non-ASCII names can come back mangled with U+FFFD,
        which made lookups miss and fall back to a stale root copy.
        """
        infohash = infohash.lower()
        dl = self.dl_dir(infohash)
        ent = self._items.get(infohash)
        if ent:
            p = dl / str(ent.get("filename") or "")
            if p.is_file():
                return p
        try:
            for p in sorted(dl.iterdir()):
                if p.is_file() and p.suffix.lower() != ".torrent":
                    return p
        except OSError:
            pass
        return None

    def root_path(self, infohash: str) -> Path | None:
        """The infohash-named file at the cache root, if present."""
        infohash = infohash.lower()
        try:
            for p in self.cache_dir.glob(infohash + ".*"):
                if p.is_file():
                    return p
        except OSError:
            pass
        return None

    def get(self, infohash: str) -> Path | None:
        """Best-known local path for a downloaded track, or None.

        Prefers the file in the download dir: that is the one libtorrent keeps
        writing to. The infohash-named root link is only a fallback, because a
        copy made from a still-running download would freeze at that size.
        """
        infohash = infohash.lower()
        payload = self.payload_path(infohash)
        if payload is not None:
            return payload
        return self.root_path(infohash)

    def ext(self, infohash: str) -> str:
        ent = self._items.get(infohash.lower())
        return str(ent.get("ext") or "") if ent else ""

    def entries(self) -> dict[str, dict]:
        return dict(self._items)

    def for_reseed(self) -> list[tuple[str, Path, str | None]]:
        """(infohash, save_dir, metainfo_path) pairs for re-seeding after restart."""
        out = []
        for infohash, ent in self._items.items():
            if self.payload_path(infohash) is None:
                continue
            dl = self.dl_dir(infohash)
            torrent = ent.get("torrent")
            torrent_path = str(self.cache_dir / torrent) if torrent else None
            out.append((infohash, dl, torrent_path))
        return out

    # -- registration ------------------------------------------------------------

    def register_downloaded(
        self, infohash: str, downloaded: Path, metainfo: bytes | None = None
    ) -> Path:
        """Register a download (possibly still in progress) and index it.

        ``metainfo`` (bencoded torrent) is saved next to the data so the node
        can re-seed after a restart. The returned path is safe to serve from
        while the download continues: it is either the still-growing file in
        the download dir or a hardlink to it, never a copy.
        """
        infohash = infohash.lower()
        downloaded = Path(downloaded)
        ext = downloaded.suffix.lower()
        target = self.cache_dir / f"{infohash}{ext}"
        served = downloaded
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                try:
                    # Path.hardlink_to does not exist on Python 3.9, and a plain
                    # copy here would snapshot a still-running download.
                    os.link(downloaded, target)
                    served = target
                except OSError:
                    # Filesystem without hardlink support: keep serving the
                    # real download-dir file so it keeps growing.
                    pass
            else:
                served = target
        except Exception:
            served = downloaded  # serve from the download dir as a fallback
        entry = {"filename": downloaded.name, "ext": ext}
        if metainfo:
            try:
                dl_dir = self.dl_dir(infohash)
                dl_dir.mkdir(parents=True, exist_ok=True)
                tpath = dl_dir / f"{infohash}.torrent"
                tpath.write_bytes(metainfo)
                entry["torrent"] = str(tpath.relative_to(self.cache_dir))
            except Exception:
                pass
        self._items[infohash] = entry
        self._save()
        return served
