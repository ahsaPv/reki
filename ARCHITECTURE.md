# Reki — Architecture Overview

## 1. High-level Description

Reki is a self-hosted **music streaming server** with **Subsonic API compatibility**
and an **optional P2P (BitTorrent) layer** for sharing music across a network of
nodes. Each node:

- Maintains a **local SQLite library** of indexed audio files (`data/tracks.db`);
- Optionally **seeds every local track as a single-file torrent**;
- Can **download remote tracks** from peers via BitTorrent when a client requests
  a song not present locally;
- Serves audio with range-request support, embedded cover art, lyrics (.lrc / ID3),
  and on-the-fly transcoding (MP3 → Opus);
- Exposes a **Subsonic-compatible REST API** (`/rest/*`) so any Subsonic client
  (DSub, Ultrasonic, Navidrome, etc.) can browse, search, and stream.

By default (`storage=local`, `catalog=local` in `config.ini`) the system runs as a
standard local music server. Switching both to `p2p` activates BitTorrent seeding,
manifest sync with a central tracker, and remote track resolution.

### Core files at a glance

| File / folder                        | Purpose                                          |
|--------------------------------------|--------------------------------------------------|
| `api.py`                             | FastAPI entrypoint: Subsonic + custom endpoints, P2P status SSE |
| `tracker.py`                         | Central manifest-catalog service (separate process) |
| `app/config.py`                      | Settings loader (`config.ini` + env vars)        |
| `app/models/track.py`                | Shared `TrackMetadata` dataclass                 |
| `app/providers/factory.py`            | Provider DI: switches local / P2P implementations |
| `app/providers/catalog.py`           | `SqliteCatalogProvider`, `P2PCatalogProvider`    |
| `app/providers/storage.py`           | `LocalDiskStorageProvider`, `P2PStorageProvider` |
| `app/providers/similarity.py`        | Local cosine-similarity over embeddings          |
| `app/subsonic/router.py`             | All Subsonic `/rest/*` endpoints                 |
| `app/subsonic/response.py`           | XML/JSON envelope rendering                      |
| `app/subsonic/schemas.py`            | Shape builders for Subsonic elements               |
| `app/subsonic/auth.py`               | Subsonic auth validation                           |
| `app/subsonic/userdata.py`           | Playlists, star/scrobble storage                 |
| `app/p2p/runtime.py`                 | `P2PRuntime` singleton: session + cache + sync   |
| `app/p2p/torrent_client.py`           | libtorrent wrapper (seed / download / stream reads) |
| `app/p2p/sync.py`                    | Manifest push/pull, `NetworkTrackStore`          |
| `app/p2p/cache_index.py`             | Download cache layout + indexing                   |
| `app/p2p/timing.py`                  | Libtorrent alert timing log (diagnostics)        |
| `extract.py`                         | Scans library → `tracks.db`, extracts embeddings   |
| `merge.py`                           | Merges per-node embeddings / IDs                 |
| `scan_library.py`                    | Library scanning utility                           |
| `scan_share_lyrics.py`               | Lyric-finding helper                               |

---

## 2. Architecture Layers (Top to Bottom)

```
┌───────────────────────────────────────────────── Subsonic client / Web player
│
├── FastAPI router layer (api:app)
│   ├── _ViewSuffixMiddleware          (/rest/* → /rest/*.view)
│   ├── Exception handlers             → Subsonic error envelope
│   └── app.include_router(subsonic_router)  │ rest/* endpoints
│
├── Business logic layer
│   ├── get_catalog() → TrackCatalogProvider
│   ├── get_storage() → TrackStorageProvider
│   └── get_similarity(SimilarityEngine)
│
├── Provider abstraction (switchable via config.ini / env)
│   ├── catalog  = SqliteCatalogProvider      │ P2PCatalogProvider
│   ├── storage  = LocalDiskStorageProvider   │ P2PStorageProvider
│   └── similarity = LocalEmbeddingSimilarityEngine
│
├── Data sources
│   ├── SQLite `data/tracks.db`            tracks, user_scrobbles, playlists, ...
│   ├── NumPy `.npy` `embeddings.npy` / `ids.npy`  cosine-similarity vectors
│   ├── On-disk audio files (.mp3, .flac, ...)
│   └── [P2P] BitTorrent torrent session + cache dir
│
├── P2P layer (optional)
│   ├── TorrentClient (libtorrent)          seeding / downloading / range reads
│   ├── P2PSync                             manifest push/pull cycle
│   ├── CacheIndex                          download tracking + reseed
│   └── TimingProbe                         alert-based latency diagnostics
│
├── External services
│   ├── Tracker server `tracker.py`         manifest catalog, peer registry
│   └── BitTorrent tracker (opentracker)    peer exchange for data layer
│
└── Persistence / on-disk state
    ├── config.ini                           Node settings
    ├── data/tracks.db                       Library + user state
    ├── data/embeddings.npy + ids.npy        Similarity vectors
    ├── data/p2p_torrents/*.torrent          Cached metainfo (fast restart)
    ├── data/p2p_seeds.json                  Seed-cache mapping
    ├── data/p2p_network_tracks.json         Merged network manifest
    └── data/p2p_cache/                      Downloaded remote tracks + index
```

---

## 3. Detailed Component Descriptions

### 3.1 Configuration (`app/config.py`)

- Reads `config.ini` from the node's base directory (env-priority: default < file < env var).
- Supports multiple nodes on one machine via `REKI_BASE_DIR` + separate configs.
- Key sections: `[paths]`, `[providers]`, `[subsonic]`, `[p2p]`.
- The provider selection (`storage`, `catalog`) gates whether the P2P runtime starts at all — local mode **never** loads libtorrent.

### 3.2 Providers (`app/providers/`)

#### `factory.py` — Dependency Injection

- Lazy creation of catalog, storage, and similarity providers based on config.
- Uses module-level `_catalog`, `_storage`, `_similarity` singletons to avoid repeated initialization.
- P2P providers import lazily: from their runtime only if the corresponding provider is `"p2p"`.
- Each endpoint uses `Depends(get_catalog)`, `Depends(get_storage)` for clean DI.

#### `catalog.py` — Catalog abstraction (`TrackCatalogProvider`)

Abstract class → two implementations:

**[`SqliteCatalogProvider`](app/providers/catalog.py:85)** (local mode):
- On first access, loads all rows from `tracks` table into memory (_tracks list, _by_id dict).
- Builds a folder-key → album mapping (_album_dicts) and artist index (_artists).
- Supports search over title/artist/album (case-insensitive), list albums by various sorts, random songs, starred/frequent/recent albums.
- Tracks keyed by integer `id`; availability = `"local"`.

**[`P2PCatalogProvider`](app/providers/catalog.py:340)** (P2P mode):
- Wraps a local `SqliteCatalogProvider` + P2P's `NetworkTrackStore` + `CacheIndex`.
- Merges local and network tracks into unified search / browse results.
- Network tracks keyed by infohash (string); grouped into virtual albums (`net/<artist>/<album>`).
- The `_ensure_index()` method lazily builds the network index from the last manifest pull, guarded by a signature check to skip re-scanning if nothing changed.
- Search results include both local and remote hits; albums combine local and net entries.

#### `storage.py` — Storage abstraction (`TrackStorageProvider`)

Abstract class → two implementations:

**[`LocalDiskStorageProvider`](app/providers/storage.py:224)** (local mode):
- Resolves track id → file path via catalog callback.
- Reads cover art (embedded APIC/covr + sidecar `cover.jpg` / `folder.jpg`).
- Parses `.lrc` synced lyrics with offset handling; reads embedded USLT/lyrics tags via mutagen.
- `read_tag_info()` extracts bit_rate, genre, track number, year from ID3 tags.

**[`P2PStorageProvider`](app/providers/storage.py:444)** (P2P mode):
- Proxies local tracks to LocalDisk provider; for remote tracks (infohash ids), downloads on demand via torrent client.
- `_ensure_remote()`: checks cache → deduplicates with inflight lock → downloads → registers in cache index.
- Cover art: reads ID3 header from first ~1 MB of cached file; if no cached file and torrent is downloading, waits for the head pieces and parses those bytes (never triggers a new download just to get cover art).
- `read_file_range()`: waits for piece coverage before reading from the sparse file used by libtorrent.
- Lyrics: stubbed out for remote tracks (no `.lrc` sidecars available on torrent-only tracks).

### 3.3 P2P Layer (`app/p2p/`)

#### [`TorrentClient`](app/p2p/torrent_client.py) — BitTorrent session

- Wraps a single `libtorrent.session`; pumps alerts in a daemon thread.
- **Seeding**: Creates single-file torrents with fixed piece size (264 KiB) and deterministic creator string ("reki"). Cached .torrent files on disk avoid re-hashing after restart.
- **Downloading**: Magnet URLs + tracker announce. Waits only for the first piece (enables early streaming). Sequential mode for forward-only fetch.
- **Range reads**: `wait_for_range()` maps byte ranges to pieces and waits until all are downloaded; sets piece deadlines for unrequested regions.
- **Multi-interface fix**: Auto-detects the default-route interface via Windows `route print` / Linux `/proc/net/route`; binds outgoing connections and tracker announces to that interface only (avoids stalls from Docker/WSL/link-local interfaces).
- **Peer dialing**: Known peers from the manifest layer are dialed via `connect_peer()` immediately, in parallel with tracker announce. Direct peer IPs from the tracker endpoint bypass DHT/bootstrap latency.
- **uTP disabled by default** for outgoing connections: avoids the ~3.5s connect timeout when UDP is filtered on peers. Inbound uTP remains enabled.

#### [`P2PSync`](app/p2p/sync.py) — Manifest synchronization

- `build_local_manifest()`: enumerates all local tracks from `tracks.db`, seeds each one (using cached .torrent files on restart), collects manifest records (infohash, artist, title, album, duration, size).
- `push_manifest()`: POST `{peer_id, port, ip, tracks[]}` to tracker `/manifest`.
- `pull_manifest()`: GET merged manifest from tracker; builds `NetworkTrackStore` (tracks from other nodes only), persisted as JSON.
- Background task: pushes/pulls every `sync_interval` seconds (default 60s).

#### [`NetworkTrackStore`](app/p2p/sync.py:100) — Network track cache

- In-memory dict keyed by infohash + on-disk JSON persistence.
- Excludes this node's own tracks from its store (they are in the local SQLite catalog).
- Stores per-track peer endpoints `(ip, port)` learned from tracker scrape responses.

#### [`CacheIndex`](app/p2p/cache_index.py) — Download cache

Layout:

```
<p2p_cache>/
  <infohash><ext>               ← hardlink or direct path to downloaded data (convenience)
  _dl/<infohash>/<filename>     ← libtorrent's sparse file (real data, keeps growing)
  _dl/<infohash>/<infohash>.torrent  ← cached metainfo for reseed
  index.json                    ← {infohash: {filename, ext, torrent}}
```

Uses hardlinks on POSIX; falls back to direct serving when the filesystem doesn't support them. Never copies — copying a still-downloading file would snapshot it at its current size.

### 3.4 Tracker Service (`tracker.py`)

Standalone FastAPI process (runs separately from nodes).

**Endpoints**:
- `GET /health` — liveness check
- `POST /manifest` — node pushes its tracks + endpoints; deduplicates per infohash
- `GET /manifest` — returns merged manifest with `_live_peers()` (fresh endpoints per track)
- `GET /peers/{infohash}` — live seeder list for one track
- `GET /nodes` — count of unique peer_ids that announced recently

**Data model**:
- `_tracks`: dict[infohash → manifest record] — global library index
- `_peers`: dict[infohash → dict[(ip, port) → meta]] — seeder endpoints with TTL (10 min)
- `_nodes`: dict[peer_id → seen_timestamp] — live node count counter

**Peer validation**: Only public/globally-routable IP addresses are accepted; LAN/local addresses are rejected. The tracker records the source IP of each POST when `ip` param is empty, allowing NAT-aware nodes to report their external address via `announce_ip`.

### 3.5 Subsonic API (`app/subsonic/router.py`)

110+ endpoints implementing Subsonic spec 1.16.1:

| Category | Endpoints |
|---|---|
| System | `/ping`, `/getLicense`, `/getMusicFolders`, `/getIndexes`, `/getMusicDirectory` |
| Admin/extensions | `/getInternetRadioStations`, `/getPlayQueue`, `/getBookmarks`, `/getShares`, `/getPodcasts`, `/getUser`, `/getScanStatus`, `/startScan`, ... |
| Navigation | `/getArtists`, `/getArtist`, `/getAlbum`, `/getAlbumList`(+2), `/getGenres` |
| Search | `/search3`, `/search2`, `/getSearch` |
| Metadata | `/getSong`, `/getTopSongs`, `/getArtistInfo`(+2), `/getAlbumInfo`(+2) |
| Lyrics | `/getLyrics`, `/getLyricsBySongId` |
| User state | `/star`, `/unstar`, `/setRating`, `/scrobble`, `/getStarred`(+2) |
| Playlists | `/getPlaylists`, `/getPlaylist`, `/createPlaylist`, `/updatePlaylist`, `/deletePlaylist` |
| Streaming | `stream`, `download`, `getCoverArt`, `getSimilarSongs`(+2), `getSims` |

**Key mechanisms**:
- **Auth**: Shared-secret Subsonic auth (APK hash method) via `app/subsonic/auth.py`.
- **XML/JSON rendering**: All responses go through `to_xml()` or JSON; controlled by `?f=` parameter. Custom `_envelope()` wraps data in `<subsonic-response>` with proper namespace, version, and type attributes.
- **Cover art**: Tries embedded artwork first (ID3 APIC / MP4 covr), then sidecar images (`cover.jpg`, `folder.jpg`, etc.) in the album directory and parent.
- **Transcoding**: When `?format=opus` or `?format=mp3` is requested, streams through a subprocess Piping ffmpeg to stdout (codec selection mapped by format name).
- **Range requests**: Full HTTP range request parsing for partial content streaming (206 Partial Content).

### 3.6 Web Player (`static/index.html`, `/stream/*`, `/track-icon/*`)

Custom lightweight web player at `GET /` that:
- Uses the non-standard API in `api.py` (`/tracks`, `/album`, `/artist`, `/recommend`, `/favorites`, `/history`) for its own UI.
- Streams audio via the standard Subsonic-compatible `stream/{track_id}` endpoint (with Range header support).
- Fetches cover art from `/track-icon/{track_id}`.
- Displays lyrics via `/lyrics/{track_id}`.
- Supports track favorites and playback history for the authenticated user.

---

## 4. Data Flows

### 4.1 Playback Flow

**Local mode**:
1. Client calls `GET /rest/stream.view?id=<track_id>` or web player calls `/stream/<id>`
2. Server resolves `path = catalog.resolve_path(track_id)` → local file
3. Parses HTTP Range header → computes `[start, end]` byte window
4. Calls `storage.read_file_range(tid, start, end)` → reads and returns (data, start, end)
5. Returns with appropriate status code: 206 Partial Content or 200 OK

**P2P mode**:
1. Same entry point, but storage is `P2PStorageProvider`
2. For remote track (infohash id): checks local cache → misses → triggers torrent download
3. TorrentClient downloads first piece → returns path to sparse file in `_dl/<infohash>/`
4. Caches the mapping via CacheIndex so subsequent reads skip the download
5. `read_file_range()` waits for required pieces → reads from the libtorrent-managed sparse file
6. The download continues in background; the track is automatically seeded after completion

### 4.2 P2P Seed Lifecycle

```
Startup:
  build_local_manifest()   → enumerate tracks.db, hash files (or load cached .torrent)
  push_manifest()          → POST own tracks to tracker
  pull_manifest()          → GET merged manifest from tracker

Every sync_interval seconds:
  push_manifest()          → re-announce own tracks
  pull_manifest()          → refresh network store

Requesting a remote track (infohash):
  _ensure_remote(infohash) → torrent_client.download()
    → magnet + bt_tracker announced to opentracker
    → peers from manifest / live tracker query dialed directly
    → first piece downloaded → sparse file accessible → player starts streaming
    → full download completes → auto-seeded on next cycle

Node shutdown:
  sync.stop()              → cancel background task
  client.stop()            → pause session, save seed cache
  (on restart): reseed from cached .torrents / downloaded files in cache
```

### 4.3 Similarity Recommendations

1. `extract.py` produces `embeddings.npy` (vectors) and `ids.npy` (track IDs) using CLAP model from `laion-clap`.
2. `/api/recommend?track_id=N&n=15` computes cosine similarity: normalizes all vectors, dot product with target, returns top-N tracks ranked by similarity score.
3. The provider layer (`app/providers/similarity.py`) wraps this as `find_similar(track_id, limit)`.

---

## 5. Directory Structure

```
reki/
├── api.py                     # FastAPI entrypoint (921 lines)
├── tracker.py                 # Central manifest-catalog service (177 lines)
├── config.ini                 # Node configuration
├── requirements.txt           # Dependencies (torch, laion-clap, mutagen, numpy, sklearn, fastapi, uvicorn, libtorrent)
├── extract.py                 # Library scan + embedding extraction
├── merge.py                   # Embedding/ID merging across nodes
├── scan_library.py            # Library scanning utility
├── scan_share_lyrics.py       # Lyric-finding helper
│
├── app/
│   ├── __init__.py
│   ├── config.py              # Settings (167 lines)
│   ├── models/
│   │   └── track.py           # TrackMetadata dataclass (32 lines)
│   ├── providers/
│   │   ├── factory.py         # DI wiring (141 lines)
│   │   ├── catalog.py         # SqliteCatalog + P2PCatalog (584 lines)
│   │   ├── storage.py         # LocalDiskStorage + P2PStorage (683 lines)
│   │   └── similarity.py     # Cosine-similarity (72 lines)
│   ├── subsonic/
│   │   ├── router.py          # Subsonic REST endpoints (1134 lines)
│   │   ├── response.py        # XML/JSON envelope + error codes (153 lines)
│   │   ├── schemas.py         # Shape builders
│   │   ├── auth.py            # Shared-secret authentication
│   │   └── userdata.py       # Playlist, star, scrobble storage
│   └── p2p/
│       ├── runtime.py         # P2PRuntime singleton (64 lines)
│       ├── torrent_client.py  # libtorrent wrapper (743 lines)
│       ├── sync.py            # Manifest push/pull (375 lines)
│       ├── cache_index.py     # Download cache index (162 lines)
│       └── timing.py          # Alert-based latency diagnostics (136 lines)
│
├── data/
│   ├── tracks.db              # SQLite library + user state
│   ├── embeddings.npy         # CLAP embedding vectors
│   ├── ids.npy                # Track ID index for embeddings
│   ├── p2p_torrents/          # Cached .torrent metainfo files
│   ├── p2p_seeds.json         # Seed cache mapping
│   ├── p2p_network_tracks.json# Merged network manifest
│   ├── p2p_cache/             # Downloaded remote tracks + index
│   └── timing/                # Per-download latency CSV logs
│
├── static/
│   ├── index.html             # Web player UI
│   ├── network.html           # P2P status page
│   └── default-cover.svg      # Fallback cover art
│
└── diagnostics/               # Timing diagnostics results
    └── results/
```

---

## 6. Observations and Improvement Opportunities

### High-impact issues

| # | Category | Description | Impact | Effort |
|---|----------|-------------|--------|--------|
| 1 | **P2P catalog** | `list_albums()` for P2PCatalogProvider returns empty or stale when combining local + remote. The album lists don't properly show tracks from the network. | Remote users can't browse albums of shared content | Medium |
| 2 | **Missing P2P lyrics** | `P2PStorageProvider.read_lyrics()` always returns `None` for infohash ids. Lyrics are never shown for remote tracks even when embedded in the audio file. | Poor UX for streaming remote tracks | Low-Medium (need to read tag from partial download) |
| 3 | **Account storage** | Subsonic token authentication still uses plaintext passwords stored in SQLite. Protect the database and backups. | Database access exposes credentials | High |
| 4 | **Embedding similarity only local** | `find_similar()` only works on local embeddings. Remote tracks discovered via P2P can never be recommended, and their embeddings aren't available for the cluster. | Recommendations degrade as more content goes remote | High (need distributed vector index) |

### Medium-impact improvements

| # | Category | Description | Impact | Effort |
|---|----------|-------------|--------|--------|
| 5 | **P2P cache eviction** | No mechanism for cache size limits — downloaded tracks accumulate indefinitely. `CacheIndex` has no TTL or max-size policy. | Disk growth unbounded | Low-Medium |
| 6 | **Tracker persistence** | `tracker.py` stores everything in memory (`_tracks`, `_peers`, `_nodes`). On restart, the entire network manifest is lost until nodes re-announce (up to 10 minutes). | Temporary data loss on tracker restart | Medium |
| 7 | **No genre support** | `genres()` always returns `[]` in both catalog providers. Genres from ID3 tags are never read or stored. | Genre-based browsing unavailable | Low |
| 8 | **Streaming stability during download** | While a remote track is downloading, range requests wait for pieces (`wait_for_range`). If the torrent stalls (all peers disconnect), playback deadlocks after RANGE_TIMEOUT (120s). | Playback can freeze and fail | Medium |
| 9 | **Health check gaps** | P2P status page polls `GET /health` on the tracker but has no timeout guard if the HTTP reader hangs. `_tracker_opener` uses a Python default opener without socket keep-alive tuning. | Rare hangs in health checks | Low |

### Architectural observations

- **Provider abstraction is well-designed**: The strategy pattern (local/P2P providers) cleanly decouples business logic from data source. Adding new sources (e.g., NFS, cloud storage) requires only a new provider implementation.
- **Hybrid peer discovery is innovative**: Using both the centralized manifest tracker for known-seeder IPs and standard BitTorrent tracker/DHT as fallback provides fast start without losing decentralization resilience.
- **Cache layout with hardlinks minimizes I/O**: Serving from libtorrent's sparse file directly avoids double-copying; the hardlink at the cache root is just a different path to the same inode.
- **Timing diagnostics are valuable but opaque**: CSV logs under `data/timing/` capture exact latency of each download phase, but no aggregation or visualization exists — this data should feed into a monitoring dashboard.
- **Web player at `/static/index.html` is independent from Subsonic clients**: It uses custom endpoints (`/tracks`, `/album`, `/recommend`) rather than the Subsonic API, meaning the browser uses HTTP Basic with the same accounts as Subsonic.

### Low-priority / cleanup items

| # | Category | Description |
|---|----------|-------------|
| 10 | Code style | `api.py` mixes `connect_db()` calls with the provider pattern in some endpoints (`/tracks`, `/album`) — these bypass the catalog/storage abstractions entirely. |
| 11 | Health check transport | `_tracker_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))` creates a new opener per call site; should be a class-level constant or cached session. |
| 12 | Subsonic `/getOpenSubsonicExtensions` | Returns hardcoded extension list instead of dynamically advertising supported features based on runtime config. |
| 13 | Transcoding process leaks | If ffmpeg crashes unexpectedly, the Piped subprocess stdout is not properly cleaned up on all return paths in `_transcode_stream`. |

## Upgrading existing installations

The web player and web API require HTTP Basic authentication. The server ignores
`X-User`. Subsonic clients keep their existing authentication protocol. Both
interfaces reject the default password `admin` for non-loopback clients.
Before enabling remote access or a local reverse proxy, run
`python set_password.py admin` in the server environment and use HTTPS.
The command updates an existing account in the configured database. Changing
the bootstrap environment variables alone does not update existing accounts.

Keep the scan manifest beside the active `tracks.db`, for example with
`scan_library.py --out data/manifest.csv` and `merge.py --out-dir data`.
Back up the database, manifest and vector files together before upgrading.
IDs follow paths. Moving a file to a new path can assign a new ID.
New chunks record fingerprints of the path, size and modification time
from the manifest. Use fresh output files when rerunning extraction on old
chunks. Only use `merge.py --allow-legacy-chunks` after independently matching
the old IDs and audio files to the current manifest.
