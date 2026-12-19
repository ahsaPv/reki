"""Manifest sync between a reki node and the central tracker.

The node seeds every local track as a torrent (once, cached across restarts
via small ``.torrent`` files), pushes its manifest to the tracker and
periodically pulls the merged network manifest into a
:class:`NetworkTrackStore` (separate from the local ``tracks`` table).
"""

from __future__ import annotations

import asyncio
import uuid
import json
import os
import sqlite3
import time
from ..cover_id import valid_cover
import re
import urllib.parse
import urllib.request
from pathlib import Path

from .torrent_client import TorrentClient

MANIFEST_FIELDS = ("infohash", "v1", "v2", "artist", "title", "album", "duration", "size", "filename")

_HTTP_TIMEOUT = 15.0
# Endpoints per track carried by the manifest; enough for direct dialing.
_MAX_PEERS_PER_TRACK = 10


def _norm_peers(raw) -> list[dict]:
    """Normalize the manifest's per-track peer list: [{"ip", "port"}, ...]."""
    out: list[dict] = []
    if not isinstance(raw, list):
        return out
    for p in raw:
        try:
            if isinstance(p, dict):
                ip = str(p.get("ip") or "").strip()
                port = int(p.get("port") or 0)
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                ip = str(p[0] or "").strip()
                port = int(p[1] or 0)
            else:
                continue
        except (TypeError, ValueError):
            continue
        if ip and 0 < port < 65536:
            out.append({"ip": ip, "port": port})
        if len(out) >= _MAX_PEERS_PER_TRACK:
            break
    return out


def _get_json(url: str):
    try:
        with urllib.request.urlopen(url, timeout=_HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _post_json(url: str, body: dict):
    try:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST"
        )
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def _norm_record(rec: dict) -> dict | None:
    infohash = str(rec.get("infohash") or "").strip().lower()
    if not re.fullmatch("[0-9a-f]{40}", infohash):
        return None
    return {
        "infohash": infohash,
        "cover": valid_cover(rec.get("cover")),
        "v1": str(rec.get("v1") or ""),
        "v2": str(rec.get("v2") or ""),
        "artist": str(rec.get("artist") or ""),
        "title": str(rec.get("title") or ""),
        "album": str(rec.get("album") or ""),
        "duration": float(rec.get("duration") or 0.0),
        "size": int(rec.get("size") or 0),
        "filename": str(rec.get("filename") or ""),
        # Nodes known to seed this track right now (from the tracker). The
        # search/manifest layer hands these to the torrent client so a
        # download can dial them directly, without a tracker announce
        # round-trip first.
        "peers": _norm_peers(rec.get("peers")),
        "sources": rec.get("sources") if isinstance(rec.get("sources"), int) else None,
        "last_seen": rec.get("last_seen") if isinstance(rec.get("last_seen"), (int, float)) else None,
    }


class NetworkTrackStore:
    """In-memory index of the network's tracks, persisted as a small JSON file.

    Deliberately separate from the local SQLite ``tracks`` table: only tracks
    announced by OTHER nodes live here.
    """

    def __init__(self, persist_path: Path):
        self._path = Path(persist_path)
        self._tracks: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        try:
            data = json.loads(self._path.read_text("utf-8"))
            if isinstance(data, list):
                for rec in data:
                    norm = _norm_record(rec)
                    if norm:
                        self._tracks[norm["infohash"]] = norm
        except Exception:
            return

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self._tracks.values()), ensure_ascii=False), "utf-8")
            tmp.replace(self._path)
        except Exception:
            pass

    @staticmethod
    def _without_peers(tracks: dict[str, dict]) -> dict[str, dict]:
        """Peer endpoints are ephemeral runtime data: exclude them when
        deciding whether the persisted index changed."""
        return {
            ih: {k: v for k, v in rec.items() if k not in ("peers", "last_seen")}
            for ih, rec in tracks.items()
        }

    def replace_from_tracker(self, records: list[dict], own_infohashes: set[str]) -> bool:
        """Swap in the merged tracker manifest, skipping this node's own tracks."""
        # Retain saved song metadata even after a tracker restart.
        tracks = {ih: dict(rec, peers=[], sources=0) for ih, rec in self._tracks.items()
                  if ih not in own_infohashes}
        for rec in records:
            norm = _norm_record(rec)
            if norm and norm["infohash"] not in own_infohashes:
                tracks[norm["infohash"]] = norm
        changed = self._without_peers(tracks) != self._without_peers(self._tracks)
        self._tracks = tracks
        if changed:
            self._save()
        return changed

    def add_search_hits(self, records):
        changed = False
        for rec in records:
            norm = _norm_record(rec)
            if norm and norm["infohash"] not in self._tracks:
                self._tracks[norm["infohash"]] = norm
                changed = True
        if changed:
            self._save()

    def get(self, infohash: str) -> dict | None:
        return self._tracks.get(infohash.lower())

    def all(self) -> list[dict]:
        return list(self._tracks.values())

    def infohashes(self) -> set[str]:
        return set(self._tracks)

    def __len__(self) -> int:
        return len(self._tracks)


class P2PSync:
    """Builds/pushes the local manifest and keeps the network index fresh."""

    def __init__(
        self,
        client: TorrentClient,
        db_path: str,
        data_dir: Path,
        cache_dir: Path,
        tracker_url: str,
        sync_interval: float = 60.0,
        announce_ip: str = "",
    ):
        self.client = client
        self.db_path = str(db_path)
        self.cache_dir = Path(cache_dir)
        self.data_dir = Path(data_dir)
        self.tracker_url = (tracker_url or "").rstrip("/")
        self.sync_interval = max(5.0, float(sync_interval))
        # Address other nodes should dial to reach this node's torrent port.
        # Empty = the tracker records the source IP it sees.
        self.announce_ip = (announce_ip or "").strip()
        # Paths and ports are often identical on different home servers.
        identity = self.data_dir / "p2p_node_id"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not identity.exists():
            identity.write_text(uuid.uuid4().hex, encoding="ascii")
        self.peer_id = "reki-" + identity.read_text("ascii").strip()

        name = "p2p_network_tracks.json" if self.tracker_url else "dht_search_hits.json"
        self.store = NetworkTrackStore(self.data_dir / name)
        self.own_infohashes: set[str] = set()
        # Unix timestamp of the last successful manifest pull (status page).
        self.last_sync: float | None = None

        self._local_records: list[dict] = []
        self._paths = {}
        from .covers import Covers
        self.covers = Covers(client, self.data_dir / "p2p_covers")
        self._cover_task = None
        self._torrent_dir = self.data_dir / "p2p_torrents"
        self._seed_cache_path = self.data_dir / "p2p_seeds.json"
        self._task: asyncio.Task | None = None
        self._stopped = False

    # -- local manifest -----------------------------------------------------------

    def _load_seed_cache(self) -> dict:
        try:
            data = json.loads(self._seed_cache_path.read_text("utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_seed_cache(self, cache: dict) -> None:
        try:
            self._seed_cache_path.write_text(json.dumps(cache, ensure_ascii=False), "utf-8")
        except Exception:
            pass

    def build_local_manifest(self) -> list[dict]:
        """Seed every local track and return its manifest records.

        Blocking (hashes files on first run). Reuses cached ``.torrent`` files
        on later starts to avoid re-hashing the whole library.
        """
        self._torrent_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(
                "SELECT id, path, artist, title, duration FROM tracks ORDER BY id"
            ).fetchall()
        finally:
            conn.close()

        seed_cache = self._load_seed_cache()
        records: list[dict] = []
        cache_dirty = False
        for _tid, path, artist, title, duration in rows:
            if not path or not os.path.isfile(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            try:
                ent = seed_cache.get(path)
                ih = None
                if (
                    isinstance(ent, dict)
                    and ent.get("mtime") == st.st_mtime
                    and ent.get("size") == st.st_size
                ):
                    torrent_file = self._torrent_dir / f"{ent.get('infohash')}.torrent"
                    if torrent_file.is_file():
                        ih = self.client.seed_torrent_cache(str(torrent_file), str(Path(path).parent))
                        if ih:
                            ih = ih.lower()
                if not ih:
                    ih = self.client.seed(path, torrent_dir=str(self._torrent_dir))
                    cache_dirty = True
            except Exception:
                # One unreadable/broken file must not stop seeding the library.
                continue
            seed_cache[path] = {"infohash": ih, "mtime": st.st_mtime, "size": st.st_size}
            if self.tracker_url:
                self._paths[ih] = path
            self.own_infohashes.add(ih)
            records.append(
                {
                    "infohash": ih,
                    **self.client.hashes_for(ih),
                    "artist": artist or "",
                    "title": title or Path(path).stem,
                    "album": Path(path).parent.name or "",
                    "duration": float(duration or 0.0),
                    "size": st.st_size,
                    "filename": Path(path).name,
                }
            )
        if cache_dirty:
            self._save_seed_cache(seed_cache)
        if self.tracker_url:
            self._local_records = records
        return records

    # -- tracker communication ------------------------------------------------------

    def push_manifest(self) -> bool:
        if not self.tracker_url:
            return False
        resp = _post_json(
            f"{self.tracker_url}/manifest",
            {
                "peer_id": self.peer_id,
                "interval": self.sync_interval,
                "port": self.client.session_port() or self.client.listen_port,
                "ip": self.announce_ip,
                "tracks": [r for r in self._local_records if os.path.isfile(self._paths[r["infohash"]])],
            },
        )
        return resp is not None

    def pull_manifest(self) -> bool:
        """Refresh the network store from the tracker.

        The merged manifest carries, per track, the endpoints of nodes that
        currently seed it (see tracker.py). The torrent client dials those
        directly via connect_peer() when a download starts, in parallel with
        the BitTorrent announce.
        """
        if not self.tracker_url:
            return False
        data = _get_json(f"{self.tracker_url}/manifest")
        if data is None:
            return False
        changed = self.store.replace_from_tracker(data, self.own_infohashes)
        self.last_sync = time.time()
        return changed

    def other_peers(self, infohash: str | None = None) -> list[tuple[str, int]]:
        """Known (ip, port) endpoints of nodes seeding ``infohash``.

        Sourced from the last manifest pull, so calling this costs no network
        round-trip. Returns [] when nothing is known (the caller falls back to
        the tracker announce). With no infohash there is nothing useful to
        return; the old "dial everything" behavior is gone.
        """
        if not infohash:
            return []
        rec = self.store.get(infohash)
        peers = _norm_peers((rec or {}).get("peers"))
        return [
            (p["ip"], p["port"]) for p in peers if not self._is_self((p["ip"], p["port"]))
        ]

    def fetch_live_peers(self, infohash: str, timeout: float = 3.0) -> list[tuple[str, int]]:
        """Ask the central tracker for the current seeder endpoints of a track.

        Blocking HTTP call (run from a thread); best effort. Used when the
        manifest snapshot has no peers for this track yet.
        """
        if not self.tracker_url:
            return []
        url = f"{self.tracker_url.rstrip('/')}/peers/{urllib.parse.quote(str(infohash).lower())}"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:
            return []
        peers = _norm_peers((data or {}).get("peers"))
        return [
            (p["ip"], p["port"]) for p in peers if not self._is_self((p["ip"], p["port"]))
        ]

    def _is_self(self, endpoint: tuple[str, int]) -> bool:
        ip, port = endpoint
        if port != (self.client.session_port() or self.client.listen_port):
            return False
        return bool(self.announce_ip) and ip == self.announce_ip

    # -- lifecycle --------------------------------------------------------------------

    async def start(self) -> list[dict]:
        self._stopped = False
        loop = asyncio.get_running_loop()
        # Torrent creation reads/hashes every local file: run in a thread.
        records = await loop.run_in_executor(None, self.build_local_manifest)
        if not self.tracker_url:
            return records
        await asyncio.to_thread(self.push_manifest)
        await asyncio.to_thread(self.pull_manifest)
        self._task = asyncio.create_task(self._run_forever())
        self._cover_task = asyncio.create_task(self.covers.publish(self._local_records, self._paths))
        return records

    async def _run_forever(self) -> None:
        while not self._stopped:
            await asyncio.sleep(self.sync_interval)
            try:
                await asyncio.to_thread(self.push_manifest)
                await asyncio.to_thread(self.pull_manifest)
            except Exception:
                continue

    async def stop(self) -> None:
        self._stopped = True
        if self._cover_task:
            self._cover_task.cancel()
            await asyncio.gather(self._cover_task, return_exceptions=True)
        if self._task is not None:
            self._task.cancel()
            self._task = None
