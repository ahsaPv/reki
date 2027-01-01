"""Radio coordination. No worker, playback or HTTP side effects."""

from app.config import settings

from .index import cache, catalog, readonly, verify
from .queue import select
from .ranking import RadioError, rank
from .requests import Next


def user_sets(cfg, user, cat):
    with readonly(cfg.db_path) as db:
        db.execute("BEGIN")
        favorites = {
            t
            for (t,) in db.execute("SELECT track_id FROM user_starred WHERE user=?", (user,))
            if t in cat.paths
        }
        heard = {
            t
            for (t,) in db.execute("SELECT DISTINCT track_id FROM user_scrobbles WHERE user=?", (user,))
            if t in cat.paths
        }
    return favorites, heard


def recommend(spec, user, cfg=settings):
    cat = catalog(cfg)
    if not set(spec.track_ids).issubset(cat.paths):
        raise RadioError("Неизвестный локальный ID")
    personal = user_sets(cfg, user, cat) if isinstance(spec, Next) else ()
    for _ in range(2):
        index = cache.get(cfg, cat, spec)
        other = cache.get(cfg, cat, spec.common_with) if spec.common_with else None
        if (
            other
            and "revision" in index.info
            and "revision" in other.info
            and index.info["revision"] != other.info["revision"]
        ):
            continue
        result = rank(index, spec, other)
        response = select(result, spec, *personal)
        if other:
            response["common_with"] = other.info
        # A cached vector may have gone stale since the snapshot. Check both
        # seeds and output before publishing, then rebuild once on mismatch.
        ids = spec.track_ids + [item["id"] for item in response["items"]]
        expected = {
            i: ix.fingerprints[i]
            for ix in (index, other)
            if ix is not None
            for i in ids
            if i in ix.fingerprints
        }
        if verify(cat.paths, expected) == set(expected):
            return response
        cache.clear()
    raise RadioError("Библиотека изменилась во время запроса. Обновите профиль")
