"""Exact per-feature comparisons. Missing rows are represented by NaN internally."""

from dataclasses import dataclass
from functools import lru_cache, partial
from weakref import proxy

import numpy as np

FORMULA = "radio-2.1"
ENERGY = ("rms_dbfs_median", "rms_dbfs_iqr", "attacks_per_second")


def unit(x):
    norm = np.linalg.norm(x.astype(np.float64), axis=-1, keepdims=True)
    if not np.all(np.isfinite(norm) & (norm > 0)):
        raise ValueError("Invalid vector")
    return (x / norm).astype(np.float32)


def segments(windows, counts, seed, block=512):
    """Bidirectional best matches, excluding padded rows from both reductions."""
    a = windows[seed, : counts[seed]]
    result = np.full(len(windows), np.nan)
    for start in range(0, len(windows), block):
        b = windows[start : start + block]
        n = counts[start : start + block]
        valid = np.arange(b.shape[1]) < n[:, None]
        m = np.einsum("ad,bwd->baw", a, b)
        m = np.where(valid[:, None, :], m, -np.inf)
        forward = m.max(axis=2).mean(axis=1)
        backward = np.where(valid, m.max(axis=1), 0).sum(axis=1) / np.maximum(n, 1)
        result[start : start + len(b)] = np.where(n, (forward + backward) / 2, np.nan)
    return np.clip(result, -1, 1)


def bpm_similarity(a, b):
    d = np.log2(b) - np.log2(a)
    return np.maximum.reduce(
        [penalty * np.exp(-0.5 * ((d - k) / 0.10) ** 2) for k, penalty in ((-1, 0.8), (0, 1.0), (1, 0.8))]
    )


def key_similarity(a, b):
    # Pitch classes C=0..B=11, minor keys encoded as 12..23.
    same_mode = (a >= 12) == (b >= 12)
    distance = (b - a) % 12
    relative = (~same_mode) & (distance == (3 if a >= 12 else 9))
    fifth = same_mode & np.isin(distance, [5, 7])
    return np.where(np.isfinite(b), np.select([b == a, relative, fifth], [1.0, 0.8, 0.6], 0.2), np.nan)


@dataclass(frozen=True)
class Track:
    id: int
    title: str
    artist: str
    album: str
    duration: float
    identity: str
    folder: str


class Index:
    """One immutable-after-build profile/revision. No user or queue data."""

    def __init__(self, tracks, info):
        self.tracks = tracks
        self.row = {t.id: i for i, t in enumerate(tracks)}
        self.info = info
        self.size = n = len(tracks)
        self.columns = {k: np.full(n, np.nan) for k in ("bpm", "key", "valence", "arousal")}
        self.columns["energy"] = np.full((n, 3), np.nan)
        self.raw_mood = np.full((n, 2), np.nan)
        self.counts = np.zeros(n, dtype=int)
        self.classes = None
        self.invalid = 0
        # A bound method here would keep hundreds of MB alive until cyclic GC.
        self.similarity = lru_cache(maxsize=96)(partial(Index._similarity, proxy(self)))

    def put(self, i, group, meta, arrays):
        if group == "acoustic":
            bpm, key, mode = meta.get("bpm"), meta.get("key"), meta.get("mode")
            if bpm and np.isfinite(bpm) and bpm > 0 and meta.get("tempo_confidence", 0) >= 0.65:
                self.columns["bpm"][i] = bpm
            if (
                type(key) is int
                and 0 <= key < 12
                and mode in ("major", "minor")
                and meta.get("key_gap", 0) >= 0.08
                and meta.get("key_correlation", 0) >= 0.5
            ):
                self.columns["key"][i] = key + 12 * (mode == "minor")
            self.columns["energy"][i] = [meta.get(k, np.nan) for k in ENERGY]
            return
        mean = arrays["mean"]
        if group == "mood":
            if mean.shape != (2,):
                raise ValueError("Mood shape")
            self.raw_mood[i] = mean
            self.columns["valence"][i], self.columns["arousal"][i] = np.clip((mean - 1) / 8, 0, 1)
        elif group == "style":
            classes = meta["classes"]
            if (
                mean.shape != (400,)
                or np.any((mean < 0) | (mean > 1))
                or len(classes) != 400
                or (self.classes is not None and classes != self.classes)
            ):
                raise ValueError("Style schema")
            if "style" not in self.columns:
                self.columns["style"] = np.full((self.size, 400), np.nan, np.float32)
                self.classes = classes
            self.columns["style"][i] = unit(np.sqrt(mean))
        elif group == "clap":
            limit = self.info["windows"]
            if mean.ndim != 1 or not 1 <= mean.size <= 4096:
                raise ValueError("CLAP shape")
            vector = unit(mean)
            if "clap_mean" not in self.columns:
                self.columns["clap_mean"] = np.full((self.size, mean.size), np.nan, np.float32)
                self.columns["clap_segments"] = np.zeros((self.size, limit, mean.size), np.float32)
            self.columns["clap_mean"][i] = vector
            w = arrays.get("windows")
            if w is not None and w.ndim == 2 and 0 < len(w) <= limit and w.shape[1] == mean.size:
                self.columns["clap_segments"][i, : len(w)] = unit(w)
                self.counts[i] = len(w)

    def finish(self):
        self.available = {}
        for k, x in self.columns.items():
            if k == "clap_segments":
                mask = self.counts > 0
            else:
                mask = np.isfinite(x) if x.ndim == 1 else np.isfinite(x).all(axis=1)
            self.available[k] = mask
        energy = self.columns["energy"][self.available["energy"]]
        self.scale = np.ones(3)
        if len(energy):
            q1, q3 = np.percentile(energy, [25, 75], axis=0)
            self.scale = np.where(q3 - q1 > 1e-6, q3 - q1, 1.0)
        return self

    def valid(self, key):
        if key in self.available:
            return self.available[key]
        return np.zeros(self.size, bool)

    def _similarity(self, seed, key, formula=FORMULA):
        x = self.columns[key]
        a = x[seed]
        if key in ("style", "clap_mean"):
            return np.clip(np.einsum("ij,j->i", x, a), -1, 1).astype(float)
        if key == "clap_segments":
            return segments(x, self.counts, seed)
        if key in ("valence", "arousal"):
            return np.exp(-0.5 * ((x - a) / 0.15) ** 2)
        if key == "bpm":
            return bpm_similarity(a, x)
        if key == "key":
            return key_similarity(a, x)
        if key == "energy":
            return np.exp(-0.5 * np.mean(((x - a) / self.scale) ** 2, axis=1))
        raise KeyError(key)

    def summary(self, key, i):
        if not self.valid(key)[i]:
            return None
        v = self.columns[key][i]
        if key.startswith("clap"):
            return {"dimensions": int(v.shape[-1]), "windows": int(self.counts[i]) or None}
        if key == "style":
            return [self.classes[j] for j in np.argsort(-v, kind="stable")[:3]]
        if key in ("valence", "arousal"):
            return {"raw": float(self.raw_mood[i, int(key == "arousal")]), "normalized": float(v)}
        if key == "key":
            return {"key": int(v % 12), "mode": "minor" if v >= 12 else "major"}
        if key == "energy":
            return dict(zip(ENERGY, v.tolist()))
        return float(v)
