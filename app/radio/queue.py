"""Stateless selection. Only the returned client context advances the session."""

import math
import random
from collections import Counter

RATIOS = {"favorite": (75, 20, 5), "heard": (20, 65, 15), "new": (0, 0, 100)}
GROUPS = ("favorite", "heard", "new")
UNKNOWN = {"", "unknown", "unknown artist", "неизвестный исполнитель", "неизвестен"}


def group(tid, favorites, heard):
    return "favorite" if tid in favorites else "heard" if tid in heard else "new"


def quota(preset, counts):
    if preset == "any":
        return None
    target = RATIOS[preset]
    n = sum(counts.values()) + 1
    j = max((k for k in range(3) if target[k]), key=lambda k: n * target[k] - 100 * counts[GROUPS[k]])
    counts[GROUPS[j]] += 1
    return GROUPS[j]


def penalty(t, recent, diversity):
    artist = t.artist.strip().casefold()
    artists = sum(artist == r.artist.strip().casefold() for r in recent) if artist not in UNKNOWN else 0
    albums = sum(t.folder == r.folder for r in recent) if t.folder else 0
    return diversity / 100 * (0.12 * artists + 0.08 * albums)


def choose(pool, tracks, scores, last, spec, rng):
    if rng is None or spec.preset == "legacy":
        return pool[0], 0.0, "sorted"
    penalties = [penalty(tracks[i], last, spec.diversity) for i in pool]
    adjusted = [float(scores[i]) - p for i, p in zip(pool, penalties)]
    if spec.strictness == 100 or len(pool) == 1:
        j = max(range(len(pool)), key=adjusted.__getitem__)
        return pool[j], penalties[j], "sorted"
    best = max(adjusted)
    temperature = 0.015 + 0.24 * (1 - spec.strictness / 100) ** 2
    weights = [math.exp((s - best) / temperature) / (1 + j / len(pool)) for j, s in enumerate(adjusted)]
    j = rng.choices(range(len(pool)), weights=weights)[0]
    return pool[j], penalties[j], "weighted_random"


def select(result, spec, favorites=None, heard=None):
    tracks = result.index.tracks
    preview = favorites is None
    response = {
        "items": [],
        "diagnostics": result.diagnostics.copy(),
        "index": result.index.info,
        "track_ids": spec.track_ids,
        "combination": spec.combination,
        "weights": spec.active(),
    }
    diag = response["diagnostics"]
    offset, recent, last, rng = 0, [], [], None
    width, preset, relax = spec.limit, "any", False
    if not preview:
        ctx = spec.context
        offset, recent, quotas = ctx.offset, list(ctx.recent_ids), ctx.quotas.model_dump()
        rng = random.Random(f"{ctx.seed}/{ctx.batch}")
        width = round(spec.limit * (3 + 27 * (1 - spec.strictness / 100)))
        preset, relax = spec.familiarity, spec.relax
        last = [tracks[result.index.row[t]] for t in recent[-10:] if t in result.index.row]
        categories = [group(t.id, favorites, heard) for t in tracks]
        counts = Counter(categories)
        diag.update(
            library={k: counts[k] for k in GROUPS},
            history_count=len(heard),
            pool_width=width,
            shortages={},
            selected={},
        )
    excluded = {tracks[result.index.row[t]].identity for t in recent if t in result.index.row}
    positions = [{i: j + 1 for j, i in enumerate(order)} for order in result.orders]
    pools = [[i for i in order if tracks[i].identity not in excluded][:width] for order in result.orders]
    # Do not release a recent ID to meet a quota if unseen matching
    # tracks still exist deeper in the ranking, outside the allowed pool.
    unseen = set()
    if not preview and spec.allow_repeats:
        unseen = {i for order in result.orders for i in order if tracks[i].identity not in excluded}
    picked = set()
    lanes = len(pools)
    for _ in range(spec.limit):
        want = quota(preset, quotas) if not preview else None
        options = []
        for target in [want, None] if want and relax else [want]:
            for step in range(lanes):
                lane = (offset + step) % lanes
                options = [
                    i for i in pools[lane] if i not in picked and (not target or categories[i] == target)
                ]
                if options:
                    break
            if options:
                break
            # Reuse only when all eligible unique options are exhausted.
            if (
                not preview
                and spec.allow_repeats
                and not any(target is None or categories[i] == target for i in unseen)
            ):
                for tid in recent:
                    i = result.index.row.get(tid)
                    if i is None or i in picked or (target and categories[i] != target):
                        continue
                    for step in range(lanes):
                        lane = (offset + step) % lanes
                        if i in positions[lane]:
                            options = [i]
                            break
                    if options:
                        break
            if options:
                break
            if target:
                missing = diag["shortages"]
                missing[target] = missing.get(target, 0) + 1
        if not options:
            if want:
                continue
            break
        scores = result.scores[lane]
        i, cost, method = choose(options, tracks, scores, last, spec, rng)
        t = tracks[i]
        picked.add(i)
        unseen.discard(i)
        score = float(scores[i])
        source = spec.track_ids[lane] if lanes > 1 or len(spec.track_ids) == 1 else None
        item = {
            "id": t.id,
            "artist": t.artist or "Неизвестный исполнитель",
            "title": t.title,
            "duration": t.duration,
            "album": t.album or "Без альбома",
            "availability": "local",
            "icon_url": f"/track-icon/{t.id}",
            "cover_url": f"/track-icon/{t.id}",
            "source_id": source,
            "rank": positions[lane][i],
            "position": len(picked),
            "score": score,
            "adjusted_score": score - cost,
        }
        if spec.explain:
            item["explanation"] = {
                "sources": result.explain(lane, i),
                "penalty": cost,
                "selection": method,
                "quota": want,
                "group": None if preview else categories[i],
                "relaxed": bool(want and want != categories[i]),
                "repeated": t.id in recent,
            }
        response["items"].append(item)
        offset = (lane + 1) % lanes
        if not preview:
            last = (last + [t])[-10:]
            if t.id in recent:
                recent.remove(t.id)
            recent.append(t.id)
            actual = diag["selected"]
            actual[categories[i]] = actual.get(categories[i], 0) + 1
    if not preview:
        response["context"] = {
            "seed": ctx.seed,
            "batch": ctx.batch + 1,
            "offset": offset,
            "recent_ids": recent[-50000:],
            "quotas": quotas,
        }
    if not picked:
        response["reason"] = (
            "no_comparable_tracks"
            if not diag["candidates"]
            else "quota_unavailable"
            if diag.get("shortages")
            else "exhausted"
        )
    return response
