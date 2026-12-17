"""Dependency-injection factories for the three provider abstractions.

Each factory reads the configured provider name and returns the matching
implementation. ``local`` (default) uses the SQLite/disk implementations;
``p2p`` merges the local catalog with the network manifest store and fetches
audio bytes through the torrent client. P2P modules are imported lazily so
the default mode never touches libtorrent.
"""

from __future__ import annotations

import sqlite3

from ..config import settings
from .catalog import SqliteCatalogProvider, TrackCatalogProvider
from .similarity import LocalEmbeddingSimilarityProvider, SimilarityProvider
from .storage import LocalDiskStorageProvider, TrackStorageProvider


def _user_db_path() -> str:
    return str(settings.db_path)


def _connect_user_db() -> sqlite3.Connection:
    conn = sqlite3.connect(_user_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def create_catalog() -> TrackCatalogProvider:
    name = settings.catalog_provider
    if name == "local":
        return SqliteCatalogProvider(db_path=settings.db_path)
    if name == "p2p":
        from ..p2p.runtime import get_runtime
        from .catalog import P2PCatalogProvider

        rt = get_runtime()
        return P2PCatalogProvider(db_path=settings.db_path, store=rt.sync.store, cache=rt.cache)
    raise ValueError(f"Unknown catalog provider: {name}")


def create_storage() -> TrackStorageProvider:
    name = settings.storage_provider
    if name == "local":
        catalog = create_catalog()

        async def resolve(track_id: int) -> str | None:
            return await catalog.resolve_path(track_id)

        return LocalDiskStorageProvider(resolve)
    if name == "p2p":
        from ..p2p.runtime import get_runtime
        from .storage import P2PStorageProvider

        rt = get_runtime()
        local_catalog = SqliteCatalogProvider(db_path=settings.db_path)

        async def resolve(track_id: int | str) -> str | None:
            if isinstance(track_id, str):
                return None
            return await local_catalog.resolve_path(track_id)

        return P2PStorageProvider(
            local=LocalDiskStorageProvider(resolve),
            client=rt.client,
            sync=rt.sync,
            cache=rt.cache,
            cache_dir=settings.p2p_cache_dir,
        )
    raise ValueError(f"Unknown storage provider: {name}")


def _sync_resolve_path(catalog: SqliteCatalogProvider):
    def resolve(track_id: int) -> str | None:
        cache = catalog._path_cache
        if track_id in cache:
            return cache[track_id]
        conn = sqlite3.connect(settings.db_path)
        try:
            row = conn.execute("SELECT path FROM tracks WHERE id = ?", (track_id,)).fetchone()
            path = row[0] if row else None
        finally:
            conn.close()
        cache[track_id] = path
        return path

    return resolve


def create_similarity() -> SimilarityProvider:
    catalog = create_catalog()

    async def get_track(track_id: int) -> TrackMetadata | None:
        return await catalog.get_by_id(track_id)

    name = settings.similarity_provider
    if name == "local":
        return LocalEmbeddingSimilarityProvider(
            get_track=get_track,
            embeddings_path=settings.embeddings_path,
            ids_path=settings.ids_path,
        )
    raise ValueError(f"Unknown similarity provider: {name}")


from ..models.track import TrackMetadata  # noqa: E402


# ---- FastAPI dependency wiring --------------------------------------------
# Each endpoint depends on the factories through Depends() below. We use
# module-level singletons so the embedded arrays/DB caches are loaded once.

_catalog = None


def get_catalog() -> TrackCatalogProvider:
    global _catalog
    if _catalog is None:
        _catalog = create_catalog()
    return _catalog


_storage = None


def get_storage() -> TrackStorageProvider:
    global _storage
    if _storage is None:
        _storage = create_storage()
    return _storage


_similarity = None


def get_similarity() -> SimilarityProvider:
    global _similarity
    if _similarity is None:
        _similarity = create_similarity()
    return _similarity
