"""Storage abstraction for track audio files.

Endpoints that need bytes (``stream``/``download``/``getCoverArt``) must go
through ``TrackStorageProvider``, never touch the filesystem directly. That
makes it the single place to swap once a P2P layer lands: a track may not be
present on local disk and has to be fetched from the network.
"""

from __future__ import annotations

import asyncio
import io
import os
import re
from abc import ABC, abstractmethod
from pathlib import Path
from typing import AsyncIterator, NamedTuple


class FileHandle(NamedTuple):
    path: str
    size: int
    content_type: str


class Lyrics(NamedTuple):
    synced: bool
    lines: list[dict]


class TrackStorageProvider(ABC):
    """Abstract access to a track's audio bytes.

    Track ids are local SQLite ids (int) or network infohashes (str).
    """

    @abstractmethod
    async def get_file_path_or_stream(
        self, track_id: int | str
    ) -> FileHandle | AsyncIterator[bytes]:
        """Resolve a track to either a local path (with size + mimetype) or an
        async byte stream (future P2P case when no full local file exists)."""

    @abstractmethod
    async def is_available_locally(self, track_id: int | str) -> bool:
        """True if the track can be served right now without network wait."""

    @abstractmethod
    async def ensure_available(self, track_id: int | str) -> None:
        """Trigger retrieval if not local (currently a no-op; later triggers
        e.g. a torrent download)."""

    @abstractmethod
    async def read_cover(self, track_id: int | str) -> tuple[bytes, str] | None:
        """Return (cover_bytes, mime) for a track, or None. Locally this reads
        embedded artwork then a sidecar cover file; a P2P layer would return
        artwork from the network/peer."""

    @abstractmethod
    async def read_tag_info(self, track_id: int | str) -> dict:
        """Return best-effort extra tag fields (bit_rate, size, track no, genre,
        year ...) so song metadata enrichment stays inside the provider layer."""

    @abstractmethod
    async def read_lyrics(self, track_id: int | str) -> Lyrics | None:
        """Return synchronized lyrics from a sidecar ``.lrc`` file, or plain
        lyrics from embedded tags, or None when the track has none."""

    @abstractmethod
    async def read_file_range(
        self, track_id: int | str, start: int | None, end: int | None
    ) -> tuple[bytes, int, int] | None:
        """Read bytes [start, end] (inclusive), returning (data, start, end).
        Returns (data, 0, size-1) for a full read when start/end are None.
        Returns None if the track is unavailable."""

    @abstractmethod
    async def iter_file_bytes(self, track_id: int | str) -> AsyncIterator[bytes] | None:
        """Stream the whole file as bytes (used for transcoding / raw pipe)."""


MIME_BY_EXT = {
    ".mp3": "audio/mpeg",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".aac": "audio/aac",
    ".ogg": "audio/ogg",
    ".wav": "audio/wav",
    ".opus": "audio/opus",
}


def guess_mimetype(path: str) -> str:
    ext = Path(path).suffix.lower()
    return MIME_BY_EXT.get(ext, "application/octet-stream")


def _embedded_cover(f) -> tuple[bytes, str] | None:
    """Embedded artwork from an opened mutagen file: ID3 APIC, MP4 covr or
    FLAC/ogg PICTURE blocks."""
    tags = getattr(f, "tags", None)
    if tags is not None:
        if hasattr(tags, "getall"):
            for frame in tags.getall("APIC"):
                mime = (getattr(frame, "mime", None) or "image/jpeg").lower()
                mime = mime.replace("image/jpg", "image/jpeg")
                data = bytes(getattr(frame, "data", b""))
                if data:
                    return data, mime
        if hasattr(tags, "get"):
            covr = tags.get("covr")
            if covr:
                data = bytes(covr[0] if isinstance(covr, list) else covr)
                if data:
                    return data, "image/jpeg"
    for pic in getattr(f, "pictures", None) or []:
        data = bytes(pic.data or b"")
        if data:
            mime = (getattr(pic, "mime", "") or "image/jpeg").lower()
            return data, mime
    return None


def read_cover_from_file(path: str, sidecar: bool = True) -> tuple[bytes, str] | None:
    """Cover for a local audio file: embedded artwork first, then a sidecar
    cover file next to (or one level above) it."""
    if not path or not os.path.isfile(path):
        return None
    try:
        from mutagen import File as MutagenFile

        cover = _embedded_cover(MutagenFile(path, easy=False))
        if cover:
            return cover
    except Exception:
        pass

    if not sidecar:
        return None
    parent = Path(path).parent
    cover_names = [
        "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
        "folder.jpg", "folder.jpeg", "folder.png", "album.jpg",
        "art.jpg", "art.png", "front.jpg",
    ]
    search_dirs = [parent, parent.parent] if parent.parent != parent else [parent]
    for d in search_dirs:
        if not d.exists():
            continue
        for name in cover_names:
            p = d / name
            if p.exists() and p.is_file():
                ext = p.suffix.lower()
                mime = "image/jpeg" if ext in (".jpg", ".jpeg") else (
                    "image/png" if ext == ".png" else "image/webp"
                )
                try:
                    return p.read_bytes(), mime
                except Exception:
                    return None
    return None


def read_cover_from_bytes(data: bytes) -> tuple[bytes, str] | None:
    """Embedded artwork parsed from the leading bytes of a partially
    downloaded audio file (ID3 tag / FLAC and MP4 headers live at the file
    start, so the first megabyte is enough in practice)."""
    if not data:
        return None
    try:
        from mutagen import File as MutagenFile

        return _embedded_cover(MutagenFile(io.BytesIO(data)))
    except Exception:
        return None


_LRC_TIMESTAMP = re.compile(r"\[(\d{1,3}):(\d{1,2}(?:[.:]\d{1,3})?)\]")
_LRC_OFFSET = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_LRC_META_TAG = re.compile(r"^\[[a-zA-Z#][^\]]*\]$")
_LRC_ENCODINGS = ("utf-8-sig", "utf-8", "cp1251", "latin-1")


def parse_lrc(text: str) -> tuple[bool, list[dict]]:
    """Parse LRC content into ``(synced, lines)``.

    ``lines`` items are ``{"start": <ms>, "value": <text>}`` for timed entries
    and ``{"value": <text>}`` otherwise. Metadata tags (``[ar:]``, ``[ti:]`` ...)
    are ignored; ``[offset:]`` shifts every timestamp. When a file has no
    timestamps at all it is returned as unsynced plain text.
    """
    offset_ms = 0
    entries: list[tuple[int, str]] = []
    plain: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        offset_match = _LRC_OFFSET.match(line)
        if offset_match:
            offset_ms = int(offset_match.group(1))
            continue
        stamps = list(_LRC_TIMESTAMP.finditer(line))
        if not stamps:
            if not _LRC_META_TAG.match(line):
                plain.append(line)
            continue
        value = _LRC_TIMESTAMP.sub("", line).strip()
        if not value:
            continue
        for stamp in stamps:
            minutes = int(stamp.group(1))
            seconds = float(stamp.group(2).replace(":", "."))
            start = int(round(minutes * 60000 + seconds * 1000)) + offset_ms
            entries.append((max(0, start), value))
    if entries:
        entries.sort(key=lambda item: item[0])
        return True, [{"start": start, "value": value} for start, value in entries]
    if plain:
        return False, [{"value": line} for line in plain]
    return False, []


class LocalDiskStorageProvider(TrackStorageProvider):
    """Resolves track ids to local files via a path-resolver callback."""

    def __init__(self, resolve_path):
        # ``resolve_path(track_id) -> str|None`` — may be a plain function or a
        # coroutine (async resolver). Provided by the catalog so storage stays
        # decoupled from SQL. Returns path or None if unknown.
        self._resolve_path = resolve_path

    async def _resolve(self, track_id: int) -> str | None:
        resolver = self._resolve_path
        if resolver is None:
            return None
        result = resolver(track_id)
        if hasattr(result, "__await__"):
            return await result
        return result

    async def get_file_path_or_stream(self, track_id: int) -> FileHandle | None:
        path = await self._resolve(track_id)
        if not path:
            return None
        if not os.path.isfile(path):
            return None
        size = os.path.getsize(path)
        return FileHandle(path=path, size=size, content_type=guess_mimetype(path))

    async def is_available_locally(self, track_id: int) -> bool:
        path = await self._resolve(track_id)
        return bool(path) and os.path.isfile(path)

    async def ensure_available(self, track_id: int) -> None:
        return None

    async def read_file_range(
        self, track_id: int, start: int | None, end: int | None
    ) -> tuple[bytes, int, int] | None:
        path = await self._resolve(track_id)
        if not path or not os.path.isfile(path):
            return None
        size = os.path.getsize(path)
        try:
            with open(path, "rb") as f:
                if start is None:
                    start = 0
                if end is None or end >= size:
                    end = size - 1
                f.seek(start)
                data = f.read(end - start + 1)
        except Exception:
            return None
        return data, start, end

    async def iter_file_bytes(self, track_id: int) -> AsyncIterator[bytes] | None:
        path = await self._resolve(track_id)
        if not path or not os.path.isfile(path):
            return None

        async def _iter():
            with open(path, "rb") as f:
                while True:
                    chunk = f.read(65536)
                    if not chunk:
                        break
                    yield chunk

        return _iter()

    async def read_cover(self, track_id: int) -> tuple[bytes, str] | None:
        path = await self._resolve(track_id)
        if not path:
            return None
        return read_cover_from_file(path)

    async def read_tag_info(self, track_id: int) -> dict:
        path = await self._resolve(track_id)
        out: dict = {}
        if not path or not os.path.isfile(path):
            return out
        try:
            out["size"] = os.path.getsize(path)
        except Exception:
            out["size"] = 0
        try:
            from mutagen import File as MutagenFile

            f = MutagenFile(path, easy=False)
            if f is not None:
                if getattr(f, "info", None) is not None:
                    out["bit_rate"] = int(getattr(f.info, "bitrate", 0) or 0)
                tags = getattr(f, "tags", None)
                if tags is not None:
                    g = getattr(tags, "getall", None)
                    if callable(g):
                        def first(key):
                            fr = g(key)
                            return str(fr[0]) if fr else None

                        for key, field in {
                            "TRCK": "track",
                            "TCON": "genre",
                            "TDRC": "year",
                            "TALB": "album",
                            "TPE1": "artist",
                        }.items():
                            val = first(key)
                            if val:
                                out[field] = val
                    else:
                        for key, field in {
                            "album": "album",
                            "genre": "genre",
                            "tracknumber": "track",
                            "date": "year",
                            "artist": "artist",
                        }.items():
                            val = tags.get(key)
                            if val:
                                out[field] = str(val[0] if isinstance(val, list) else val)
        except Exception:
            pass
        return out

    @staticmethod
    def _read_text(path: Path) -> str:
        data = path.read_bytes()
        for encoding in _LRC_ENCODINGS:
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", errors="replace")

    @staticmethod
    def _find_lrc(path: str) -> Path | None:
        audio = Path(path)
        for suffix in (".lrc", ".LRC", ".Lrc"):
            candidate = audio.with_suffix(suffix)
            if candidate.is_file():
                return candidate
        try:
            stem = audio.stem.casefold()
            for sibling in audio.parent.iterdir():
                if (
                    sibling.is_file()
                    and sibling.suffix.casefold() == ".lrc"
                    and sibling.stem.casefold() == stem
                ):
                    return sibling
        except OSError:
            return None
        return None

    @staticmethod
    def _embedded_lyrics(path: str) -> tuple[bool, list[dict]] | None:
        try:
            from mutagen import File as MutagenFile

            audio = MutagenFile(path, easy=False)
            tags = getattr(audio, "tags", None)
            if tags is None:
                return None
            text = ""
            if hasattr(tags, "getall"):
                frames = tags.getall("USLT")
                if frames:
                    text = str(getattr(frames[0], "text", "") or "")
            if not text and hasattr(tags, "get"):
                for key in ("©lyr", "lyrics", "LYRICS", "UNSYNCEDLYRICS"):
                    value = tags.get(key)
                    if value:
                        text = str(value[0] if isinstance(value, list) else value)
                        break
            lines = [{"value": line.strip()} for line in text.splitlines() if line.strip()]
            if not lines:
                return None
            return False, lines
        except Exception:
            return None

    async def read_lyrics(self, track_id: int) -> Lyrics | None:
        path = await self._resolve(track_id)
        if not path or not os.path.isfile(path):
            return None
        lrc_path = self._find_lrc(path)
        if lrc_path is not None:
            try:
                synced, lines = parse_lrc(self._read_text(lrc_path))
            except OSError:
                synced, lines = False, []
            if lines:
                return Lyrics(synced=synced, lines=lines)
        embedded = self._embedded_lyrics(path)
        if embedded is not None:
            return Lyrics(synced=embedded[0], lines=embedded[1])
        return None


def _read_file_range(path: str, start: int | None, end: int | None, size: int | None = None):
    """Shared range reader for file-backed providers.

    ``size`` overrides the on-disk size: a P2P file that is still downloading
    must be clamped against the torrent metadata, not the bytes materialized
    so far.
    """
    if size is None or size <= 0:
        size = os.path.getsize(path)
    try:
        with open(path, "rb") as f:
            if start is None:
                start = 0
            if end is None or end >= size:
                end = size - 1
            f.seek(start)
            data = f.read(end - start + 1)
    except Exception:
        return None
    return data, start, end


class P2PStorageProvider(TrackStorageProvider):
    """Local disk for local tracks + on-demand torrent download into a cache
    dir for network tracks (ids are infohashes).

    Downloaded files stay in the cache and keep being seeded (the libtorrent
    handle from the download remains in the session; the cache index keeps a
    ``<infohash><ext>`` link at the cache root for serving).
    """

    DOWNLOAD_TIMEOUT = 15.0
    # How long a single HTTP range read may wait for its pieces. A seek far
    # ahead can legitimately take a while, but it must not hang forever.
    RANGE_TIMEOUT = 12.0
    # Cover reads only need the file head (ID3 tag / FLAC+MP4 headers carry
    # the artwork), so keep their waits much shorter than playback ones.
    # A cover read must never start a download: it only waits when the
    # torrent is already downloading because a playback request added it.
    COVER_HEAD_BYTES = 1024 * 1024
    COVER_WAIT_TIMEOUT = 4.0

    def __init__(self, local: TrackStorageProvider, client, sync, cache, cache_dir):
        self._local = local
        self._client = client  # app.p2p.torrent_client.TorrentClient
        self._sync = sync  # app.p2p.sync.P2PSync
        self._cache = cache  # app.p2p.cache_index.CacheIndex
        self._cache_dir = Path(cache_dir)
        self._inflight: dict[str, asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task] = set()

    def _spawn_bg(self, coro) -> None:
        """Fire-and-forget task kept referenced until done (GC safety)."""
        task = asyncio.ensure_future(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    # -- helpers -----------------------------------------------------------------

    def _net_record(self, track_id) -> dict | None:
        if isinstance(track_id, str):
            return self._sync.store.get(track_id)
        return None

    async def _ensure_remote(self, infohash: str, timeout: float | None = None) -> Path:
        """Return the cached file path, downloading the track if needed."""
        # A previous interrupted transfer may have left an unindexed sparse
        # file. Let libtorrent verify its pieces before returning any bytes.
        def usable_cache():
            path = self._cache.get(infohash)
            if path is None or self._client is None:
                return None
            if not self._client.has_torrent(infohash):
                return None
            if not self._client.is_complete(infohash):
                self._client.resume_peers(infohash)
            return path

        cached = usable_cache()
        if cached is not None:
            return cached
        lock = self._inflight.setdefault(infohash.lower(), asyncio.Lock())
        async with lock:
            cached = usable_cache()
            if cached is not None:
                return cached
            if self._client is None:
                raise RuntimeError("torrent session is not running")
            dl_dir = self._cache.dl_dir(infohash)
            # Endpoints the search/manifest layer already knows for this
            # track (last manifest pull): dialed by download() immediately
            # after add_torrent, in parallel with the tracker announce.
            known_peers = (
                self._sync.other_peers(infohash) if self._sync is not None else []
            )
            download_task = asyncio.ensure_future(
                self._client.download(
                    infohash,
                    str(dl_dir),
                    peers=known_peers,
                    record=self._net_record(infohash),
                    timeout=timeout if timeout is not None else self.DOWNLOAD_TIMEOUT,
                )
            )
            if not known_peers:
                # Manifest snapshot has no endpoints yet: ask the tracker
                # live and dial what it returns while the announce is in
                # flight. Never blocks or fails the download itself.
                self._spawn_bg(self._attach_live_peers(infohash))
            path = await download_task
            metainfo = self._client.export_metainfo(infohash)
            return self._cache.register_downloaded(infohash, path, metainfo)

    async def _attach_live_peers(self, infohash: str) -> None:
        try:
            peers = await asyncio.to_thread(self._sync.fetch_live_peers, infohash)
        except Exception:
            return
        if not peers:
            return
        try:
            self._client.attach_peers_to(infohash, peers)
        except Exception:
            pass

    # -- TrackStorageProvider --------------------------------------------------------

    async def get_file_path_or_stream(self, track_id: int | str):
        if isinstance(track_id, str):
            if self._net_record(track_id) is None:
                return None
            try:
                path = await asyncio.wait_for(self._ensure_remote(track_id), self.DOWNLOAD_TIMEOUT)
                size = os.path.getsize(path)
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Cannot start %s (%s)", track_id, type(exc).__name__)
                return None
            if self._client is not None:
                total = self._client.torrent_size(track_id)
                if total:
                    size = int(total)
            return FileHandle(
                path=str(path),
                size=size,
                content_type=guess_mimetype(str(path)),
            )
        return await self._local.get_file_path_or_stream(track_id)

    async def is_available_locally(self, track_id: int | str) -> bool:
        if isinstance(track_id, str):
            return (self._cache.get(track_id) is not None and self._client is not None
                    and self._client.is_complete(track_id))
        return await self._local.is_available_locally(track_id)

    async def ensure_available(self, track_id: int | str) -> None:
        if isinstance(track_id, str):
            if self._net_record(track_id) is not None:
                await self._ensure_remote(track_id)
            return
        await self._local.ensure_available(track_id)

    async def read_cover(self, track_id: int | str):
        if isinstance(track_id, str):
            record = self._net_record(track_id) or {}
            if record.get("cover"):
                try:
                    art = await self._sync.covers.get(record["cover"], self._sync.other_peers(track_id))
                    if art:
                        return art
                except (RuntimeError, OSError, ValueError):
                    pass
            return await self._remote_cover(track_id)
        return await self._local.read_cover(track_id)

    async def _remote_cover(self, infohash: str):
        """Cover of a network track.

        reki torrents are single-file, so there is never a sidecar cover: the
        artwork is embedded in the audio payload. A cover read must never
        start a download — browsing the library would otherwise pull every
        visible track into the cache. So: read from the cached file when one
        exists; while the torrent is already downloading in this session
        (playback started it), wait for the leading pieces (the tag header
        with the artwork sits at the file head) and parse those bytes. When
        nothing is cached and no download is running, answer None so the
        caller shows the default cover.
        """
        infohash = str(infohash).lower()
        if self._net_record(infohash) is None:
            return None
        active = self._client is not None and self._client.has_torrent(infohash)
        if active and not self._client.is_complete(infohash):
            size = self._client.torrent_size(infohash) or 0
            if size > 0:
                end = min(size, self.COVER_HEAD_BYTES) - 1
                try:
                    ready = await self._client.wait_for_range(
                        infohash, 0, end, timeout=self.COVER_WAIT_TIMEOUT
                    )
                except Exception:
                    return None
                if not ready:
                    return None
        path = self._cache.get(infohash)
        if path is None:
            return None
        cover = read_cover_from_file(str(path), sidecar=False)
        if cover is not None:
            return cover
        if not active or self._client.is_complete(infohash):
            return None  # nothing more will arrive: the head was parsed above
        size = self._client.torrent_size(infohash) or 0
        if size <= 0:
            return None
        end = min(size, self.COVER_HEAD_BYTES) - 1
        try:
            result = _read_file_range(str(path), 0, end, size)
        except Exception:
            return None
        if not result:
            return None
        return read_cover_from_bytes(result[0])

    async def read_tag_info(self, track_id: int | str) -> dict:
        if isinstance(track_id, str):
            rec = self._net_record(track_id)
            if rec is None:
                return {}
            return {"size": int(rec.get("size") or 0)}
        return await self._local.read_tag_info(track_id)

    async def read_lyrics(self, track_id: int | str):
        if isinstance(track_id, str):
            return None  # lyrics for network tracks are stubbed out
        return await self._local.read_lyrics(track_id)

    async def read_file_range(self, track_id: int | str, start: int | None, end: int | None):
        if isinstance(track_id, str):
            path = self._cache.get(track_id)
            if path is None:
                return None
            size = None
            if self._client is not None and self._client.has_torrent(track_id):
                size = self._client.torrent_size(track_id)
                if start is None:
                    # A full read needs the whole torrent, not just first pieces.
                    ready = await self._client.wait_for_range(
                        track_id, 0, None, timeout=self.DOWNLOAD_TIMEOUT
                    )
                else:
                    ready = await self._client.wait_for_range(track_id, start, end, timeout=4)
                    if not ready:
                        self._spawn_bg(self._attach_live_peers(track_id))
                        self._client.resume_peers(track_id, stalled=True)
                        ready = await self._client.wait_for_range(
                            track_id, start, end, timeout=self.RANGE_TIMEOUT - 4
                        )
                if not ready:
                    return None
            result = _read_file_range(str(path), start, end, size)
            if result is None:
                return None
            data, rstart, rend = result
            return data, rstart, rend
        return await self._local.read_file_range(track_id, start, end)

    async def iter_file_bytes(self, track_id: int | str):
        if isinstance(track_id, str):
            path = self._cache.get(track_id)
            if path is None:
                return None
            if self._client is not None and self._client.has_torrent(track_id):
                # Streaming the whole file only makes sense once it is complete.
                ready = await self._client.wait_for_range(
                    track_id, 0, None, timeout=self.DOWNLOAD_TIMEOUT
                )
                if not ready:
                    return None

            async def _iter():
                with open(path, "rb") as f:
                    while True:
                        chunk = f.read(65536)
                        if not chunk:
                            break
                        yield chunk

            return _iter()
        return await self._local.iter_file_bytes(track_id)
