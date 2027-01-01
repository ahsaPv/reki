from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import time
import urllib.parse
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Depends, HTTPException, Query, Body, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from mutagen import File as MutagenFile

from app.config import settings
from app.track_ids import parse_id, restore_id, store_id
from app.web_auth import WebAuth
from app.streaming import stream_bytes, unavailable
from app.subsonic import userdata


BASE_DIR = Path(__file__).resolve().parent
DB_PATH = settings.db_path
STATIC_DIR = BASE_DIR / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """P2P mode bootstrap (Steps 2/3/6): torrent session + manifest sync.

    Started only when a provider is switched to "p2p"; the default local
    mode never touches the P2P layer.
    """
    p2p = None
    if settings.storage_provider == "p2p" or settings.catalog_provider == "p2p":
        from app.p2p.runtime import get_runtime

        p2p = get_runtime()
        await p2p.start()
    yield
    if p2p is not None:
        await p2p.stop()


app = FastAPI(title="Music Recommender", version="1.0", lifespan=lifespan)

from app.subsonic.response import SubsonicError, error_response  # noqa: E402
from app.subsonic.router import router as subsonic_router  # noqa: E402
from app.providers.factory import get_catalog, get_storage  # noqa: E402
from fastapi.responses import Response  # noqa: E402


# Some clients (e.g. Supersonic) call the Subsonic API without the legacy
# ".view" suffix on the endpoint name (they hit /rest/getArtists instead of
# /rest/getArtists.view). Normalize the path here so both styles work.
from starlette.types import ASGIApp, Receive, Scope, Send  # noqa: E402


class _ViewSuffixMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            path = scope.get("path", "")
            if (
                path.startswith("/rest/")
                and not path.endswith("/")
                and "." not in path.rsplit("/", 1)[-1]
            ):
                scope["path"] = path + ".view"
                raw = scope.get("raw_path", b"")
                if raw:
                    scope["raw_path"] = raw + b".view"
        await self.app(scope, receive, send)


app.add_middleware(_ViewSuffixMiddleware)
app.add_middleware(WebAuth)


@app.exception_handler(SubsonicError)
async def _subsonic_error_handler(request, exc: SubsonicError):
    fmt = request.query_params.get("f", "xml")
    return error_response(exc.code, exc.message, fmt)


@app.exception_handler(Exception)
async def _generic_error_handler(request, exc: Exception):
    # Keep unexpected failures inside the Subsonic envelope instead of leaking a
    # plain FastAPI 500 HTML/JSON body out to Subsonic clients.
    fmt = request.query_params.get("f", "xml")
    if request.url.path.startswith("/rest/"):
        return error_response(0, "Generic error", fmt)
    return JSONResponse({"detail": "Internal server error"}, status_code=500)


app.include_router(subsonic_router)
from app.radio.router import router as radio_router
app.include_router(radio_router)

def web_id(value):
    try:
        return parse_id(value)
    except ValueError:
        raise HTTPException(422, detail="Invalid track ID")


@app.get("/me")
def profile(request: Request):
    return {"username": request.state.user}


def connect_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # SQLite's built-in lower() only folds ASCII, so Cyrillic (and other
    # non-ASCII) text is left untouched. Register a Python-backed normalizer
    # so case-insensitive search works for any Unicode script.
    conn.create_function(
        "py_lower",
        1,
        lambda s: s.casefold() if isinstance(s, str) else s,
        deterministic=True,
    )
    return conn


def ensure_user_state_table():
    """Create the per-user playback state table if it does not exist yet."""
    with connect_db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_state (
                user TEXT PRIMARY KEY,
                current_track_id INTEGER,
                position REAL DEFAULT 0,
                updated_at REAL
            )
            """
        )
        conn.commit()


ensure_user_state_table()


def metadata_for_track(path: str) -> dict[str, Any]:
    meta = {"album": "Без альбома", "icon_url": ""}
    try:
        file_obj = MutagenFile(path, easy=True)
        if file_obj and getattr(file_obj, "tags", None):
            tags = file_obj.tags
            if tags.get("album"):
                meta["album"] = tags.get("album", [meta["album"]])[0]
            # try to read artist/title from file if DB lacks them
            if tags.get("artist"):
                pass
    except Exception:
        pass
    # icon from cover files nearby
    try:
        track_path = Path(path)
        parent = track_path.parent
        for candidate in [
            "cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
            "folder.jpg", "folder.jpeg", "folder.png", "album.jpg",
            "art.jpg", "art.png", "front.jpg"
        ]:
            p = parent / candidate
            if p.exists():
                meta["icon_url"] = f"/track-icon/{track_path.stem}.{track_path.suffix.lstrip('.')}/{candidate}"
                break
        if not meta["icon_url"]:
            # simple server-provided fallback icon
            default = STATIC_DIR / "default-cover.svg"
            if default.exists():
                meta["icon_url"] = "/static/default-cover.svg"
    except Exception:
        pass
    return meta


def track_to_json(row: sqlite3.Row) -> dict[str, Any]:
    path = row["path"] or ""
    track_file = Path(path)
    # collect file metadata if any
    meta = metadata_for_track(path)
    db_album = ""
    try:
        file_obj = MutagenFile(path, easy=True)
        if file_obj and file_obj.tags:
            tags = file_obj.tags
            if tags.get("album"):
                db_album = tags.get("album", [""])[0]
    except Exception:
        db_album = ""
    return {
        "id": row["id"],
        "path": path,
        "artist": row["artist"] or "Неизвестный исполнитель",
        "title": row["title"] or track_file.stem,
        "duration": float(row["duration"] or 0),
        "has_embedding": bool(row["has_embedding"]),
        "album": db_album or meta.get("album") or "Без альбома",
        "icon_url": f"/track-icon/{row['id']}",
        "cover_url": f"/track-icon/{row['id']}",
    }


def track_model_to_json(track) -> dict[str, Any]:
    """Serialize a shared TrackMetadata (local or remote) to the web shape."""
    is_remote = not isinstance(track.track_id, int)
    icon = Path("/static/default-cover.svg")
    id_field = track.track_id if is_remote else int(track.track_id)
    return {
        "id": id_field,
        "path": track.path or "",
        "artist": track.artist or "Неизвестный исполнитель",
        "title": track.title,
        "duration": float(track.duration or 0),
        "has_embedding": bool(track.has_embedding),
        "album": track.album or "Без альбома",
        "availability": track.availability,
        "icon_url": f"/track-icon/{id_field}",
        "cover_url": f"/track-icon/{id_field}",
        "_icon": str(icon),
    }


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/p2p/search")
async def search_status():
    if settings.dht_search == "off":
        return {"status": "off"}
    from app.p2p.runtime import get_runtime
    search = get_runtime().client.search
    if not search:
        return {"status": "starting"}
    return dict(search.state, libraries=len(search.roots()),
                discovery=dict(search.discovery.stats) if search.discovery else {})


@app.post("/api/p2p/search")
async def search_dht(root: str | None = Body(None, pattern=r"^[a-fA-F0-9]{40}$"),
                     q: str = Body(..., min_length=3, max_length=128),
                     catalog=Depends(get_catalog)):
    if settings.dht_search == "off":
        raise HTTPException(409, "Поиск DHT выключен")
    from app.p2p.runtime import get_runtime
    rt = get_runtime()
    search = rt.client.search
    if not search:
        raise HTTPException(503, "DHT запускается")
    if search.busy.locked():
        raise HTTPException(429, "Дождитесь окончания предыдущего поиска")
    async with search.busy:
        try:
            hits, partial, searched = await search.find(q, bytes.fromhex(root) if root else None)
        except ValueError as exc:
            raise HTTPException(422, "Проверьте индекс и запрос. Нужно слово от трёх символов") from exc
        except (TimeoutError, RuntimeError) as exc:
            raise HTTPException(504, "DHT не ответила вовремя. Повторите поиск") from exc
        remote = [r for r in hits if r["infohash"] not in rt.sync.own_infohashes]
        await asyncio.to_thread(rt.sync.store.add_search_hits, remote)
        tracks = []
        for rec in remote:
            track = await catalog.get_by_id(rec["infohash"])
            if track:
                tracks.append(track_model_to_json(track))
        return {"tracks": tracks, "partial": partial, "searched": searched}


@app.get("/tracks")
async def tracks(
    q: str = Query(default=""),
    limit: int = Query(default=150),
    catalog=Depends(get_catalog),
):
    q = (q or "").strip()
    limit = max(1, min(limit, 500))
    if q:
        _, _, songs = await catalog.search(q, song_count=limit, artist_count=0, album_count=0)
        return [track_model_to_json(t) for t in songs[:limit]]
    # no query: keep listing local tracks (original browse behaviour)
    with connect_db() as conn:
        rows = conn.execute("SELECT * FROM tracks ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE LIMIT ?", (limit,)).fetchall()
    return [track_to_json(r) for r in rows]


def _album_value(path: str) -> str:
    """Read the album tag for a single track file."""
    try:
        file_obj = MutagenFile(path, easy=True)
        if file_obj and file_obj.tags and file_obj.tags.get("album"):
            return file_obj.tags.get("album", [""])[0]
    except Exception:
        pass
    return ""


def _album_index() -> dict[str, list[int]]:
    """Build a path->album map once per request and group track ids by album name.

    Reading tags for thousands of files is slow, so we cache the mapping per
    request. Grouping by album avoids re-scanning the whole library for each
    album the client opens.
    """
    with connect_db() as conn:
        rows = conn.execute("SELECT id, path FROM tracks").fetchall()
    index: dict[str, list[int]] = {}
    for row in rows:
        album = _album_value(row["path"]) or "Без альбома"
        index.setdefault(album, []).append(row["id"])
    return index


@app.get("/album")
@app.get("/album/{album}")
def album_page(album: str | None = None, name: str | None = None):
    album_key = name if name is not None else album
    if album_key is None:
        return []
    album_key = urllib.parse.unquote_plus(album_key)
    index = _album_index()
    ids = index.get(album_key, [])
    if not ids:
        return []
    with connect_db() as conn:
        place = ",".join("?" for _ in ids)
        rows = conn.execute(
            f"SELECT * FROM tracks WHERE id IN ({place}) ORDER BY artist COLLATE NOCASE, title COLLATE NOCASE",
            ids,
        ).fetchall()
    return [track_to_json(r) for r in rows]


@app.get("/artist")
@app.get("/artist/{artist}")
def artist_page(artist: str | None = None, name: str | None = None):
    artist_key = name if name is not None else artist
    if artist_key is None:
        return []
    artist_key = urllib.parse.unquote_plus(artist_key).strip()
    artist_key_l = artist_key.lower()
    with connect_db() as conn:
        rows = conn.execute("SELECT * FROM tracks ORDER BY title COLLATE NOCASE").fetchall()
    out = []
    for row in rows:
        raw_artist = (row["artist"] or "")
        for piece in re.split(r"[;,&/|]+", raw_artist):
            n = piece.strip()
            if n and n.lower() == artist_key_l:
                out.append(track_to_json(row))
                break
    return out


@app.get("/track-icon/{track_id}")
async def track_icon(track_id: str, storage=Depends(get_storage)):
    """Cover art for a track: local int ids and network infohash ids.

    Goes through the storage provider so P2P tracks resolve the same way as
    local ones (embedded artwork first). Always answers with the default
    cover instead of an error when nothing is found.
    """
    try:
        tid = parse_id(track_id)
    except ValueError:
        return FileResponse(STATIC_DIR / "default-cover.svg")
    try:
        art = await storage.read_cover(tid)
    except Exception:
        art = None
    if art:
        data, mime = art
        return Response(content=data, media_type=mime)
    return FileResponse(STATIC_DIR / "default-cover.svg")


@app.get("/lyrics/{track_id}")
async def track_lyrics(track_id: str, storage=Depends(get_storage)):
    """Lyrics for a track: sidecar .lrc (synchronized) or embedded tags.

    Returns ``{"synced": bool, "lines": [{"start": <ms>, "value": <text>}
    | {"value": <text>}, ...]}``. Returns 404 when a track has no lyrics.
    """
    lyrics = await storage.read_lyrics(web_id(track_id))
    if not lyrics or not lyrics.lines:
        raise HTTPException(404, detail="lyrics not found")
    return {"synced": bool(lyrics.synced), "lines": lyrics.lines}


@app.post("/availability")
async def availability(ids: list[str | int] = Body(...)):
    if len(ids) > 500:
        raise HTTPException(422, "Maximum 500 tracks")
    result = {}
    local = []
    for value in ids:
        tid = web_id(value)
        if isinstance(tid, int):
            local.append(tid)
            continue
        if settings.storage_provider != "p2p":
            continue
        from app.p2p.runtime import get_runtime
        rt = get_runtime()
        rec = rt.sync.store.get(tid) or {}
        fresh = time.time() - (rt.sync.last_sync or 0) < rt.sync.sync_interval * 2 + 15
        sources = rec.get("sources") if fresh else None
        cached = rt.client.is_complete(tid) and rt.cache.get(tid) is not None
        route = None if cached else rt.client.connection_type(tid)
        state = ("cached" if cached else "online" if sources or route else
                 "offline" if sources == 0 else "unknown")
        result[tid] = dict(state=state, sources=sources, last_seen=rec.get("last_seen"),
                           route=route, last_route=rt.client.last_routes.get(tid))
    if local:
        def local_states():
            with connect_db() as db:
                marks = ",".join("?" for _ in local)
                paths = dict(db.execute(f"SELECT id, path FROM tracks WHERE id IN ({marks})", local))
            return {i: {"state": "local" if os.path.isfile(paths.get(i) or "") else "offline"}
                    for i in local}
        result.update(await asyncio.to_thread(local_states))
    return result


@app.get("/stream/{track_id}")
async def stream(track_id: str, request: Request, storage=Depends(get_storage)):
    tid = web_id(track_id)
    handle = await storage.get_file_path_or_stream(tid)
    if handle is None:
        if isinstance(tid, str):
            return unavailable()
        raise HTTPException(404, detail="file not found")
    return await stream_bytes(request, storage, tid, handle.size, handle.content_type or "audio/mpeg")


@app.get("/recommend")
def recommend(track_id: str = Query(...), n: int = Query(default=15)):
    track_id = web_id(track_id)
    if isinstance(track_id, str):
        return []
    if not settings.ids_path.is_file() or not settings.embeddings_path.is_file():
        return []
    n = max(1, min(n, 50))
    try:
        import numpy as np
        ids = np.load(settings.ids_path)
        embeddings = np.load(settings.embeddings_path)
        with connect_db() as conn:
            rows = conn.execute("SELECT * FROM tracks ORDER BY id").fetchall()
        row_by_id = {int(r["id"]): r for r in rows}
        if track_id not in row_by_id:
            raise ValueError("track not in metadata db")
        if len(ids) != len(embeddings):
            raise ValueError("embedding shape mismatch")
        id_to_index = {int(x): i for i, x in enumerate(ids.tolist())}
        if track_id not in id_to_index:
            raise ValueError("track not in embedding index")

        target_idx = id_to_index[track_id]
        target = embeddings[target_idx]
        target_norm = np.linalg.norm(target)
        if target_norm == 0:
            raise ValueError("empty target embedding")

        # normalize all vectors and compute cosine similarity
        norms = np.linalg.norm(embeddings, axis=1)
        safe_norms = np.where(norms == 0, 1.0, norms)
        normalized = embeddings / safe_norms[:, None]
        target_unit = target / target_norm
        scores = normalized @ target_unit

        scored = []
        for i, score in enumerate(scores):
            row_id = int(ids[i])
            if row_id == track_id:
                continue
            if row_id not in row_by_id:
                continue
            scored.append((float(score), row_id))

        scored.sort(key=lambda item: item[0], reverse=True)
        out = []
        for similarity, row_id in scored[:n]:
            row = row_by_id[row_id]
            tr = track_to_json(row)
            tr["similarity"] = float(max(0.0, min(1.0, similarity)))
            out.append(tr)
        if out:
            return out
        raise ValueError("no recommendations found")
    except ImportError:
        return []
    except Exception:
        # Fallback: deterministic-ish stable random seed from query can not produce NaN values.
        with connect_db() as conn:
            rows = conn.execute("SELECT * FROM tracks WHERE id != ? ORDER BY RANDOM() LIMIT ?", (track_id, n)).fetchall()
        return [dict(track_to_json(r), similarity=0.0) for r in rows]


async def _web_tracks(catalog, ids):
    tracks = []
    for tid in ids:
        track = await catalog.get_by_id(tid)
        if track is not None:
            tracks.append(track_model_to_json(track))
    return tracks


@app.get("/favorites")
async def favorites_list(request: Request, catalog=Depends(get_catalog)):
    return await _web_tracks(catalog, sorted(userdata.starred_ids(request.state.user), key=str))


@app.post("/favorites")
def add_favorite(request: Request, payload: dict[str, Any] = Body(...)):
    tid = web_id(payload.get("track_id"))
    userdata.star(request.state.user, tid)
    return {"ok": True, "user": request.state.user, "track_id": tid}


@app.delete("/favorites/{track_id}")
def remove_favorite(track_id: str, request: Request):
    tid = web_id(track_id)
    userdata.unstar(request.state.user, tid)
    return {"ok": True, "user": request.state.user, "track_id": tid}


@app.get("/history")
async def history_list(request: Request, limit: int = Query(50, ge=1, le=500),
                       catalog=Depends(get_catalog)):
    with connect_db() as conn:
        rows = conn.execute(
            "SELECT track_id FROM user_scrobbles WHERE user=? "
            "GROUP BY track_id ORDER BY MAX(id) DESC LIMIT ?", (request.state.user, limit)
        ).fetchall()
    return await _web_tracks(catalog, (restore_id(row[0]) for row in rows))


@app.post("/history")
def record_history(request: Request, payload: dict[str, Any] = Body(...)):
    userdata.record_scrobble(request.state.user, web_id(payload.get("track_id")))
    return {"ok": True}


# --- P2P status (standalone /network page, independent of the player UI) ----

# Direct (no system proxy) opener: status checks must not depend on or
# wait for the OS-configured proxy.
_tracker_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _tracker_reachable(url: str) -> bool:
    """Cheap liveness probe of the central tracker; no manifest logic involved."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/health", method="GET")
        with _tracker_opener.open(req, timeout=3.0) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _tracker_live_nodes(url: str) -> int:
    """Live node count from the REST tracker (peer_id-based, IP-free)."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/nodes", method="GET")
        with _tracker_opener.open(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return max(0, int(data.get("count") or 0))
    except Exception:
        return 0


_TORRENT_STATES = {
    0: "unknown",
    1: "checking",
    2: "downloading_metadata",
    3: "downloading",
    4: "finished",
    5: "seeding",
}


def _tracker_states(handle) -> list[dict]:
    """Per-tracker announce state from a torrent handle.

    libtorrent 2.1 python bindings return plain dicts from handle.trackers();
    older bindings return announce_entry objects. Both are supported.
    """
    out: list[dict[str, Any]] = []
    try:
        entries = handle.trackers()
    except Exception:
        return out
    for tr in entries or []:
        try:
            if isinstance(tr, dict):
                url = str(tr.get("url") or "")
                verified = bool(tr.get("verified"))
                fails = int(tr.get("fails") or 0)
                message = str(tr.get("message") or "")
                err = tr.get("last_error") or {}
                err_val = err.get("value") if isinstance(err, dict) else None
                err_cat = str(err.get("category") or "") if isinstance(err, dict) else ""
            else:
                url = str(getattr(tr, "url", "") or "")
                verified = bool(getattr(tr, "verified", False))
                fails = int(getattr(tr, "fails", 0) or 0)
                message = str(getattr(tr, "message", "") or "")
                le = getattr(tr, "last_error", None)
                err_val = getattr(le, "value", None) if le is not None else None
                err_cat = str(getattr(le, "category", "")) if le is not None else ""
            entry: dict[str, Any] = {
                "url": url,
                "working": verified and fails == 0,
                "verified": verified,
                "fails": fails,
            }
            if message:
                entry["message"] = message
            if err_val not in (None, 0, "0"):
                entry["error"] = f"{err_cat} {err_val}".strip()
            out.append(entry)
        except Exception:
            continue
    return out


def _torrent_snapshots(client) -> list[dict]:
    """Read-only per-torrent state from the node's libtorrent session."""
    out: list[dict] = []
    handles = getattr(client, "_handles", None) or {}
    for infohash, handle in list(handles.items()):
        try:
            st = handle.status()
            snap = {
                "infohash": str(infohash).lower(),
                "is_seeding": bool(st.is_seeding),
                "progress": float(st.progress or 0.0),
                "down_rate": float(st.download_payload_rate or 0.0),
                "state": _TORRENT_STATES.get(
                    int(getattr(st, "state", 0) or 0), str(getattr(st, "state", ""))
                ),
                "num_peers": int(getattr(st, "num_peers", 0) or 0),
                "list_peers": int(getattr(st, "list_peers", 0) or 0),
                "list_seeds": int(getattr(st, "list_seeds", 0) or 0),
                "num_pieces": int(getattr(st, "num_pieces", 0) or 0),
                "trackers": _tracker_states(handle),
            }
            cur = str(getattr(st, "current_tracker", "") or "")
            if cur:
                snap["current_tracker"] = cur
            out.append(snap)
        except Exception:
            continue
    return out


def _safe_scrape(client, infohash: str) -> dict:
    """Tracker-reported seeder/leecher counts for an infohash (best effort)."""
    try:
        return client.tracker_scrape(infohash)
    except Exception:
        return {}


def _cache_stats(cache_dir: Path) -> tuple[int, int]:
    """Total size in bytes and file count of the P2P cache directory."""
    size = 0
    files = 0
    try:
        for root, _dirs, names in os.walk(str(cache_dir)):
            for name in names:
                try:
                    full = os.path.join(root, name)
                    if os.path.isfile(full):
                        size += os.path.getsize(full)
                        files += 1
                except OSError:
                    continue
    except Exception:
        pass
    return size, files


_STATUS_CACHE: dict[str, Any] = {"at": 0.0, "payload": None}
_STATUS_CACHE_TTL = 1.0
_status_cache_lock: "asyncio.Lock | None" = None


def _get_status_lock() -> asyncio.Lock:
    global _status_cache_lock
    if _status_cache_lock is None:
        _status_cache_lock = asyncio.Lock()
    return _status_cache_lock


async def _build_p2p_status() -> dict[str, Any]:
    """Summary of the P2P mode for the standalone /network page.

    Never raises: every component is read defensively and missing pieces
    become zeros/None. Raw infohashes, peer addresses, file paths and
    internal errors are not exposed.
    """
    enabled = settings.storage_provider == "p2p" or settings.catalog_provider == "p2p"
    payload: dict[str, Any] = {
        "enabled": enabled,
        "tracker": {"url": settings.tracker_url, "connected": False, "last_sync": None},
        "catalog": {"local_tracks": 0, "network_tracks": 0, "nodes": 0},
        "seeding": {"count": 0},
        "downloading": [],
        "cache": {"size_bytes": 0, "files": 0},
        "bt": {"tracker_url": settings.p2p_bt_tracker, "dht_nodes": 0},
    }
    if not enabled:
        return payload

    try:
        from app.p2p.runtime import get_runtime

        rt = get_runtime()
        sync = rt.sync
        client = rt.client

        payload["tracker"]["connected"] = await asyncio.to_thread(
            _tracker_reachable, settings.tracker_url
        )
        last_sync = getattr(sync, "last_sync", None)
        if last_sync:
            payload["tracker"]["last_sync"] = time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.localtime(last_sync)
            )

        local_count = len(sync.own_infohashes)
        store = getattr(sync, "store", None)
        foreign_tracks = len(store) if store is not None else 0
        live_nodes = await asyncio.to_thread(_tracker_live_nodes, settings.tracker_url)
        payload["catalog"] = {
            "local_tracks": local_count,
            "network_tracks": foreign_tracks + local_count,
            "nodes": live_nodes or 1,  # fallback: this node itself
        }

        try:
            bt_debug = client.session_debug()
        except Exception:
            bt_debug = {}
        payload["bt"] = {
            "tracker_url": str(getattr(client, "bt_tracker", "") or ""),
            "announce_ip": str(getattr(client, "announce_ip", "") or ""),
            "dht_nodes": int(bt_debug.get("dht_nodes", 0) or 0),
            "dht_routes4": bt_debug.get("dht_routes4", 0),
            "dht_routes6": bt_debug.get("dht_routes6", 0),
            "dht_live4": bt_debug.get("dht_live4", 0),
            "dht_live6": bt_debug.get("dht_live6", 0),
            "dht_retries": bt_debug.get("dht_retries", 0),
            "dht_restarts": bt_debug.get("dht_restarts", 0),
        }

        snapshots = _torrent_snapshots(client)
        own_infohashes = set(getattr(sync, "own_infohashes", None) or set())
        payload["seeding"]["count"] = sum(
            1 for s in snapshots if s["is_seeding"] and s["infohash"] in own_infohashes
        )
        for s in snapshots:
            if s["is_seeding"]:
                continue
            label = "Трек из сети"
            rec = store.get(s["infohash"]) if store is not None else None
            if rec:
                parts = [p for p in (rec.get("artist"), rec.get("title")) if p]
                if parts:
                    label = " - ".join(parts)
            payload["downloading"].append(
                {
                    "title": label,
                    "progress": round(s["progress"], 2),
                    "speed_kbps": int(s["down_rate"] / 1000),
                    "state": s.get("state", ""),
                    "num_peers": s.get("num_peers", 0),
                    "list_peers": s.get("list_peers", 0),
                    "list_seeds": s.get("list_seeds", 0),
                    "num_pieces": s.get("num_pieces", 0),
                    "current_tracker": s.get("current_tracker", ""),
                    "trackers": s.get("trackers", []),
                    "tracker_scrape": await asyncio.to_thread(
                        _safe_scrape, client, s["infohash"]
                    ),
                }
            )

        cache_size, cache_files = await asyncio.to_thread(_cache_stats, settings.p2p_cache_dir)
        payload["cache"] = {"size_bytes": cache_size, "files": cache_files}
    except Exception:
        pass
    return payload


async def _p2p_status_cached() -> dict[str, Any]:
    """Share one status computation per second across all subscribers."""
    now = time.monotonic()
    cached = _STATUS_CACHE.get("payload")
    if cached is not None and (now - float(_STATUS_CACHE.get("at") or 0.0)) < _STATUS_CACHE_TTL:
        return cached
    async with _get_status_lock():
        now = time.monotonic()
        cached = _STATUS_CACHE.get("payload")
        if cached is not None and (now - float(_STATUS_CACHE.get("at") or 0.0)) < _STATUS_CACHE_TTL:
            return cached
        payload = await _build_p2p_status()
        _STATUS_CACHE["payload"] = payload
        _STATUS_CACHE["at"] = time.monotonic()
        return payload


@app.get("/api/p2p/status")
async def p2p_status():
    """One-shot P2P status snapshot for the /network page."""
    return await _p2p_status_cached()


@app.get("/api/p2p/status/stream")
async def p2p_status_stream(request: Request):
    """Server-Sent Events stream of the P2P status, pushed about once a second."""

    async def event_stream():
        while True:
            if await request.is_disconnected():
                break
            try:
                payload = await _p2p_status_cached()
            except Exception:
                payload = None
            if payload is not None:
                yield "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
            await asyncio.sleep(_STATUS_CACHE_TTL)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/network")
def network_page():
    """Standalone P2P status page (its own HTML file, no player UI)."""
    return FileResponse(STATIC_DIR / "network.html")


# Mount the static web UI folder for assets and js if needed
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/now-playing")
async def get_now_playing(request: Request, catalog=Depends(get_catalog)):
    """Return the last played track and position for the current user."""
    user = request.state.user
    with connect_db() as conn:
        row = conn.execute(
            "SELECT current_track_id, position FROM user_state WHERE user = ?",
            (user,),
        ).fetchone()
    if not row or row["current_track_id"] is None:
        return {"track": None, "position": 0.0}
    track = await catalog.get_by_id(restore_id(row["current_track_id"]))
    if not track:
        return {"track": None, "position": 0.0}
    return {"track": track_model_to_json(track), "position": float(row["position"] or 0.0)}


@app.post("/now-playing")
def set_now_playing(request: Request, payload: dict[str, Any] = Body(...)):
    """Persist the currently playing track and playback position for the user."""
    user = request.state.user
    raw_track_id = payload.get("track_id")
    track_id = web_id(raw_track_id)
    try:
        position = float(payload.get("position") or 0.0)
    except (TypeError, ValueError):
        position = 0.0
    with connect_db() as conn:
        conn.execute(
            """
            INSERT INTO user_state (user, current_track_id, position, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user) DO UPDATE SET
                current_track_id = excluded.current_track_id,
                position = excluded.position,
                updated_at = excluded.updated_at
            """,
            (user, store_id(track_id), position, time.time()),
        )
        conn.commit()
    return {"ok": True, "user": user, "track_id": track_id, "position": position}


@app.delete("/now-playing")
def clear_now_playing(request: Request):
    """Clear the stored now-playing state for the user."""
    user = request.state.user
    with connect_db() as conn:
        conn.execute(
            "UPDATE user_state SET current_track_id = NULL, position = 0, updated_at = ? WHERE user = ?",
            (time.time(), user),
        )
        conn.commit()
    return {"ok": True, "user": user}


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8080)
