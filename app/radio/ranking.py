"""Calibration and ranking, independent of HTTP, queue policy and user history."""

from dataclasses import dataclass

import numpy as np


class RadioError(ValueError):
    pass


def percentile(raw, eligible):
    valid = eligible & np.isfinite(raw)
    values = raw[valid]
    result = np.full(len(raw), np.nan)
    if not len(values):
        return result, "no_candidates"
    unique, inverse, counts = np.unique(values, return_inverse=True, return_counts=True)
    if len(unique) == 1:
        result[valid] = 0.5
        return result, "small_sample" if len(values) == 1 else "constant"
    ranks = np.cumsum(counts) - (counts + 1) / 2
    result[valid] = ranks[inverse] / (len(values) - 1)
    return result, None


@dataclass
class Source:
    seed: int
    weights: dict
    raw: dict
    calibrated: dict
    notes: dict
    used: set
    available_weight: np.ndarray
    coverage: np.ndarray
    score: np.ndarray

    def explain(self, index, i, factor):
        features = {}
        for key, weight in self.weights.items():
            present = key in self.raw and np.isfinite(self.raw[key][i])
            included = present and key in self.used
            effective = float(weight / self.available_weight[i]) if included else 0.0
            value = float(self.calibrated[key][i]) if present else None
            reason = None
            if key not in self.raw:
                reason = "missing_seed"
            elif not present:
                reason = "missing_candidate"
            elif not included:
                reason = self.notes[key]
            features[key] = {
                "seed": index.summary(key, self.seed),
                "candidate": index.summary(key, i),
                "weight": weight,
                "raw_similarity": float(self.raw[key][i]) if present else None,
                "normalized": value,
                "effective_weight": effective,
                "contribution": effective * value if included else 0.0,
                "missing_reason": reason,
                "note": self.notes.get(key),
            }
        base = sum(f["contribution"] for f in features.values())
        score = float(self.score[i])
        return {
            "track_id": index.tracks[self.seed].id,
            "features": features,
            "base": base,
            "coverage": float(self.coverage[i]),
            "coverage_adjustment": score - base,
            "score": score,
            "factor": factor,
            "contribution": score * factor,
        }


def rank_source(index, seed, weights, eligible, legacy):
    raw, calibrated, notes = {}, {}, {}
    for key in weights:
        if not index.valid(key)[seed]:
            notes[key] = "missing_seed"
            continue
        x = raw[key] = index.similarity(seed, key)
        if legacy:
            calibrated[key], notes[key] = x, "cosine"
        else:
            calibrated[key], notes[key] = percentile(x, eligible)
    if not raw:
        raise RadioError(f"Нет локальных признаков для трека {index.tracks[seed].id} с выбранными весами")
    # Constant features cannot distinguish candidates. If nothing distinguishes
    # them, retain valid comparisons at neutral rank and mark this tie.
    used = {k for k in raw if notes[k] not in ("constant", "small_sample")}
    if not any(notes[k] in (None, "cosine") for k in used):
        used = set(raw)
    total = sum(w for k, w in weights.items() if k in used)
    numerator, denominator = np.zeros(index.size), np.zeros(index.size)
    for k, w in weights.items():
        if k in used:
            ok = eligible & np.isfinite(calibrated[k])
            numerator[ok] += w * calibrated[k][ok]
            denominator[ok] += w
    coverage = np.clip(denominator / total, 0, 1)
    score = np.full(index.size, np.nan)
    ok = denominator > 0
    score[ok] = numerator[ok] / denominator[ok] * np.sqrt(coverage[ok])
    return Source(seed, weights, raw, calibrated, notes, used, denominator, coverage, score)


@dataclass
class RankingResult:
    index: object
    sources: list
    scores: list
    orders: list
    diagnostics: dict

    def explain(self, lane, i):
        if len(self.scores) > 1:
            factors = [float(j == lane) for j in range(len(self.sources))]
        elif len(self.sources) == 1:
            factors = [1.0]
        else:
            scores = [s.score[i] for s in self.sources]
            low = min(scores)
            factors = [0.65 / len(scores) + (0.35 / scores.count(low) if x == low else 0.0) for x in scores]
        return [s.explain(self.index, i, f) for s, f in zip(self.sources, factors) if f]


def complete(index, keys, seeds):
    mask = np.ones(index.size, bool)
    for k in keys:
        mask &= index.valid(k)
    if not mask[seeds].all():
        raise RadioError("Для строгого сравнения исходным трекам нужны все выбранные признаки")
    return mask


def rank(index, spec, other=None):
    if not set(spec.track_ids).issubset(index.row):
        raise RadioError("Неизвестный локальный ID")
    seeds = [index.row[tid] for tid in spec.track_ids]
    excluded = {index.tracks[i].identity for i in seeds}
    eligible = np.array([t.identity not in excluded for t in index.tracks], bool)
    weights = spec.active()
    if spec.strict or other is not None:
        eligible &= complete(index, weights, seeds)
    if other is not None:
        eligible &= complete(other, spec.common_with.active(), seeds)
    # Catalogues normally have unique path identities. Keep the first
    # eligible row for aliases, in stable local ID order.
    seen = set()
    for i in np.flatnonzero(eligible):
        alias = index.tracks[i].identity
        if alias in seen:
            eligible[i] = False
        seen.add(alias)
    sources = [rank_source(index, s, weights, eligible, spec.preset == "legacy") for s in seeds]
    scores = [s.score for s in sources]
    if spec.combination == "common" and len(scores) > 1:
        scores = [0.65 * np.mean(scores, axis=0) + 0.35 * np.min(scores, axis=0)]
    orders, ties = [], []
    for score in scores:
        valid = np.flatnonzero(np.isfinite(score))
        orders.append(valid[np.argsort(-score[valid], kind="stable")].tolist())
        ties.append(bool(len(valid) > 1 and np.ptp(score[valid]) == 0))
    diagnostics = {
        "candidates": int(np.isfinite(scores).any(axis=0).sum()),
        "all_tied": ties,
        "small_sample": [len(o) == 1 for o in orders],
        "sources": [{"track_id": index.tracks[s.seed].id, "notes": s.notes} for s in sources],
        "feature_counts": {k: int(index.valid(k).sum()) for k in weights},
        "invalid_groups": index.invalid,
    }
    return RankingResult(index, sources, scores, orders, diagnostics)
