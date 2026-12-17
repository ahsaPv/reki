"""Similarity search abstraction (currently local embeddings; later a
distributed vector-cluster call can be plugged in without touching endpoints)."""

from __future__ import annotations

from abc import ABC, abstractmethod

import numpy as np

from ..config import settings
from ..models.track import TrackMetadata


class SimilarityProvider(ABC):
    @abstractmethod
    async def find_similar(self, track_id: int, limit: int) -> list[TrackMetadata]: ...


class LocalEmbeddingSimilarityProvider(SimilarityProvider):
    """Nearest neighbours over the ``embeddings.npy`` / ``ids.npy`` files built
    by merge.py, using the same cosine-similarity approach as api.py."""

    def __init__(self, get_track, embeddings_path=None, ids_path=None):
        # ``get_track(track_id) -> TrackMetadata | None`` — decouples similarity
        # from the catalog so we only depend on the abstract model.
        self._get_track = get_track
        self._embeddings_path = embeddings_path or settings.embeddings_path
        self._ids_path = ids_path or settings.ids_path
        self._ids: list[int] | None = None
        self._emb: np.ndarray | None = None
        self._ids_norm: np.ndarray | None = None

    def _load(self) -> bool:
        if self._emb is not None:
            return True
        try:
            ids = np.load(self._ids_path)
            emb = np.load(self._embeddings_path)
            if len(ids) != len(emb):
                return False
            self._ids = [int(x) for x in ids]
            norms = np.linalg.norm(emb, axis=1)
            self._emb = emb / np.where(norms == 0, 1.0, norms)[:, None]
            self._id_to_index = {tid: i for i, tid in enumerate(self._ids)}
            return True
        except Exception:
            return False

    async def find_similar(self, track_id: int, limit: int) -> list[TrackMetadata]:
        if not self._load():
            return []
        if track_id in self._id_to_index:
            idx = self._id_to_index[track_id]
            target = self._emb[idx]
            scores = self._emb @ target

            scored = sorted(
                ((float(s), tid) for tid, s in zip(self._ids, scores) if tid != track_id),
                key=lambda x: x[0],
                reverse=True,
            )
            out: list[TrackMetadata] = []
            for sim, tid in scored[:limit]:
                track = self._get_track(tid)
                if hasattr(track, "__await__"):
                    track = await track
                if track is None:
                    continue
                track.extra.setdefault("similarity", sim)
                out.append(track)
            return out
        return []
