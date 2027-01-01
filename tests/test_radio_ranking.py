import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.radio.requests import Next, Preview

try:
    import numpy as np
except ImportError:
    np = None
else:
    from app.radio.queue import select
    from app.radio.ranking import RadioError, percentile, rank
    from app.radio.similarity import (
        Index,
        Track,
        bpm_similarity,
        key_similarity,
        segments,
    )


def sample(n, mood=True):
    tracks = [Track(i, str(i), "", "", 3.0, str(i), "") for i in range(n)]
    ix = Index(tracks, {"windows": 5})
    if mood:
        for i in range(n):
            ix.put(i, "mood", {}, {"mean": np.array([1 + 8 * i / n, 4.0])})
    return ix


def ids(out):
    return [t["id"] for t in out["items"]]


def run(ix, spec, fav=None, heard=None):
    out = select(rank(ix, spec), spec, fav, heard)
    json.dumps(out, allow_nan=False)
    return out


class Contract(unittest.TestCase):
    def test_validation(self):
        for bad in [[], [0, "0"], [True], [-1], [1.5], list(range(9)), ["0" * 40]]:
            with self.assertRaises(ValueError):
                Preview(track_ids=bad)
        for bad in [
            {"user": "other"},
            {"weights": {}},
            {"weights": {"key": {"weight": 0}}},
            {"weights": {"bpm": {"enabled": False, "weight": 1}}},
            {"strictness": 101},
            {"context": {"offset": 1}},
            {"context": {"seed": -2}},
            {"limit": 51},
            {"weights": {"valence": {"weight": float("inf")}}},
        ]:
            with self.assertRaises(ValueError):
                Next(track_ids=[0], **bad)

    @unittest.skipIf(np is None, "Full only")
    def test_endpoints(self):
        with tempfile.TemporaryDirectory() as root:
            env = dict(
                os.environ,
                REKI_BASE_DIR=root,
                REKI_DATA_DIR=root,
                REKI_DB_PATH=str(Path(root) / "tracks.db"),
                STORAGE_PROVIDER="local",
                CATALOG_PROVIDER="local",
                SUBSONIC_USERNAME="alice",
                SUBSONIC_PASSWORD="test-owner",
                REKI_IDS=str(Path(root) / "ids.npy"),
                REKI_EMBEDDINGS=str(Path(root) / "embeddings.npy"),
            )
            subprocess.run(
                [sys.executable, "-B", str(Path(__file__).resolve()), "web"],
                check=True,
                env=env,
                timeout=60,
            )


@unittest.skipIf(np is None, "Full only")
class Algorithms(unittest.TestCase):
    def test_winner_cache_and_coverage(self):
        ix = sample(5)
        for i, v in [(0, [1.0, 0.0]), (2, [0.0, 1.0]), (3, [-1.0, 0.0]), (4, [1.0, 0.0])]:
            ix.put(i, "clap", {}, {"mean": np.array(v), "windows": np.array([v])})
        ix.finish()
        spec = Preview(track_ids=[0], explain=True)
        a = run(ix, spec)
        self.assertEqual(ids(a)[0], 4)
        self.assertEqual(ids(run(ix, Preview(track_ids=[0], preset="mood")))[0], 1)
        self.assertEqual(
            ids(
                run(
                    ix,
                    Preview(
                        track_ids=[0],
                        weights={"clap_mean": {"weight": 100, "enabled": False}, "valence": {"weight": 1}},
                    ),
                )
            )[0],
            1,
        )
        self.assertNotIn(1, ids(run(ix, Preview(track_ids=[0], preset="clap", strict=True))))
        self.assertGreater(ix.similarity.cache_info().hits, 0)
        self.assertEqual(a, run(ix, spec))
        for t in a["items"]:
            s = t["explanation"]["sources"][0]
            base = sum(f["contribution"] for f in s["features"].values())
            self.assertAlmostEqual(base * s["coverage"] ** 0.5, t["score"])
            if t["id"] == 1:
                self.assertAlmostEqual(s["coverage"], 15 / 55)
                self.assertEqual(s["features"]["clap_mean"]["missing_reason"], "missing_candidate")
        with self.assertRaises(RadioError):
            rank(ix, Preview(track_ids=[1], preset="clap"))

    def test_segments_tempos_keys(self):
        w = np.array(
            [
                [[1.0, 0], [0, 1], [0, 0]],
                [[0.0, 1], [1, 0], [0, 0]],
                [[1.0, 0], [0, 0], [0, 0]],
                [[-1.0, 0], [0, 0], [0, 0]],
                np.zeros((3, 2)),
            ]
        )
        values = segments(w, np.array([2, 2, 1, 1, 0]), 0, block=2)
        np.testing.assert_allclose(values, [1, 1, 0.75, -0.25, np.nan])
        np.testing.assert_allclose(bpm_similarity(70.0, np.array([70, 140, 35])), [1, 0.8, 0.8])
        np.testing.assert_allclose(
            key_similarity(0, np.array([0, 21, 5, 7, 9, 12])), [1, 0.8, 0.6, 0.6, 0.2, 0.2]
        )
        self.assertEqual(key_similarity(21, np.array([0]))[0], 0.8)

    def test_style_energy_and_confidence(self):
        ix = sample(3, False)
        for i in range(3):
            y = np.zeros(400)
            y[:3] = [0.9, 0.8, 0.7]
            y[-1] = 0.5 if i != 1 else 0
            ix.put(i, "style", {"classes": list(map(str, range(400)))}, {"mean": y})
            ix.put(
                i,
                "acoustic",
                {
                    "bpm": 70,
                    "tempo_confidence": 0.2,
                    "key": 0,
                    "key_gap": 0.01,
                    "key_correlation": 0.9,
                    "mode": "major",
                    "rms_dbfs_median": -12,
                    "rms_dbfs_iqr": 3,
                    "attacks_per_second": 2 + i,
                },
                {},
            )
        ix.finish()
        self.assertFalse(ix.valid("key").any() or ix.valid("bpm").any())
        self.assertGreater(ix.similarity(0, "energy")[1], ix.similarity(0, "energy")[2])
        self.assertAlmostEqual(ix.similarity(0, "style")[1], np.sqrt(2.4 / 2.9), places=6)
        self.assertEqual(ix.summary("style", 0), ["0", "1", "2"])

    def test_ties_and_tiny(self):
        p, _ = percentile(np.array([1, 2, 2, 3]), np.ones(4, bool))
        np.testing.assert_allclose(p, [0, 0.5, 0.5, 1])
        ix = sample(4)
        ix.columns["valence"][:] = 0.4
        spec = Preview(track_ids=[1], preset="mood", explain=True)
        out = run(ix.finish(), spec)
        self.assertEqual(ids(out), [0, 2, 3])
        self.assertTrue(out["diagnostics"]["all_tied"][0])
        self.assertTrue(run(sample(2).finish(), spec)["diagnostics"]["small_sample"][0])
        self.assertEqual(run(sample(1).finish(), Preview(track_ids=[0]))["reason"], "no_comparable_tracks")

    def test_combination_and_mix(self):
        ix = sample(7).finish()
        common = Preview(track_ids=[0, 6], preset="mood", explain=True)
        out = run(ix, common)
        self.assertEqual(ids(out)[0], 3)
        for t in out["items"]:
            ss = t["explanation"]["sources"]
            self.assertAlmostEqual(t["score"], sum(s["contribution"] for s in ss))
            self.assertAlmostEqual(
                t["score"], 0.325 * sum(s["score"] for s in ss) + 0.35 * min(s["score"] for s in ss)
            )
        kw = {"track_ids": [0, 6], "preset": "mood", "combination": "mix", "strictness": 100, "limit": 1}
        a = run(ix, Next(**kw), set(), set())
        b = run(ix, Next(**kw, context=a["context"]), set(), set())
        self.assertEqual(ids(a) + ids(b), [1, 5])
        self.assertEqual(b["items"][0]["source_id"], 6)

    def test_quotas_no_history_and_replay(self):
        ix = sample(100).finish()
        fav, heard = set(range(1, 21)), set(range(1, 41))
        for preset, expected in (("favorite", [15, 4, 1]), ("heard", [4, 13, 3])):
            args = {"track_ids": [0], "familiarity": preset, "strictness": 0, "limit": 5}
            context, chosen = {"seed": 99}, []
            for _ in range(4):
                spec = Next(**args, context=context)
                out = run(ix, spec, fav, heard)
                self.assertEqual(out, run(ix, spec, fav, heard))
                context = out["context"]
                chosen += ids(out)
            self.assertEqual(len(set(chosen)), 20)
            self.assertEqual(
                [len(set(chosen) & s) for s in [fav, heard - fav, set(range(41, 100))]], expected
            )
        strict = Next(track_ids=[0], familiarity="new", limit=4)
        out = run(ix, strict, fav, heard)
        self.assertFalse(set(ids(out)) & heard)
        out = run(ix, strict, set(), set(range(100)))
        self.assertEqual(out["reason"], "quota_unavailable")
        self.assertEqual(out["diagnostics"]["shortages"]["new"], 4)
        self.assertEqual(
            len(ids(run(ix, Next(track_ids=[0], familiarity="new", relax=True), fav, set(range(100))))), 10
        )

    def test_aliases_and_strict_new(self):
        ix = sample(10).finish()
        ix.tracks[1] = Track(1, "", "", "", 3, "0", "")
        ix.tracks[4] = Track(4, "", "", "", 3, "3", "")
        self.assertEqual(ids(run(ix, Preview(track_ids=[0]))), [2, 3, 5, 6, 7, 8, 9])
        spec = Next(track_ids=[0], familiarity="new", context={"quotas": {"new": 100}})
        self.assertFalse(set(ids(run(ix, spec, {2}, {3}))) & {2, 3})
        self.assertEqual(ids(run(ix, Next(track_ids=[0], strictness=100, limit=1), set(), set())), [2])

    def test_repeat_and_diversity(self):
        ix = sample(5).finish()
        spec = {"track_ids": [0], "limit": 3, "allow_repeats": True, "strictness": 100, "explain": True}
        a = run(ix, Next(**spec), set(), set())
        b = run(ix, Next(**spec, context=a["context"]), set(), set())
        self.assertEqual(ids(a) + ids(b), [1, 2, 3, 4, 1, 2])
        self.assertEqual(b["items"][1]["explanation"]["penalty"], 0)
        exhausted = run(ix, Next(track_ids=[0], context=b["context"]), set(), set())
        self.assertEqual(exhausted["reason"], "exhausted")
        ix = sample(80).finish()
        for i in (1, 2):
            ix.tracks[i] = Track(i, "", "same", "album", 3, str(i), "folder")
        out = run(ix, Next(track_ids=[0], strictness=100, limit=2, diversity=100), set(), set())
        self.assertEqual(ids(out), [1, 3])
        ctx = {"recent_ids": list(range(1, 51))}
        out = run(ix, Next(track_ids=[0], context=ctx, allow_repeats=True), set(), set())
        self.assertFalse(set(ids(out)) & set(ctx["recent_ids"]))


def web():
    import asyncio
    import base64
    from contextlib import closing

    import api
    from app.radio import store
    from app.radio.index import cache
    from app.radio.jobs import coverage

    cfg = api.settings
    with closing(api.connect_db()) as db, db:
        db.execute("INSERT INTO app_users(username,password) VALUES ('bob','test-bob')")
        db.execute("CREATE TABLE tracks(id INTEGER PRIMARY KEY,path,artist,title,duration,has_embedding)")
        for i in range(6):
            path = cfg.data_dir / f"файл {i}.wav"
            path.write_bytes(b"fixture")
            db.execute(
                "INSERT INTO tracks VALUES (?,?,?,?,?,?)", (i, str(path), "artist", str(i), 80, int(i < 4))
            )
    api.userdata.star("alice", 1)
    api.userdata.record_scrobble("alice", 2)
    api.userdata.record_scrobble("bob", 3)
    api.userdata.record_scrobble("bob", "2" * 40)
    info = coverage(5)
    versions = {k: v["version"] for k, v in info["groups"].items()}
    rows = store.catalog(cfg)

    def write(i, mood, clap=None):
        row = rows[i]
        st = Path(row["path"]).stat()
        fp = store.source_key(row["path"], st.st_size, st.st_mtime_ns)
        with store.connect() as db:
            store.observe(db, row, fp)
            store.save(db, i, "mood", versions["mood"], fp, {}, {"mean": mood})
            if clap:
                store.save(db, i, "clap", versions["clap"], fp, {}, {"mean": clap, "windows": [clap]})

    for i in range(6):
        write(i, [i + 1, 3], [i, 1] if i < 4 else None)

    async def call(route, data, user, status, method="POST"):
        headers = [(b"host", b"test"), (b"content-type", b"application/json"), (b"x-user", b"bob")]
        if user:
            password = "test-owner" if user == "alice" else "test-bob"
            headers.append((b"authorization", b"Basic " + base64.b64encode(f"{user}:{password}".encode())))
        url = "/api/radio/" + route
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "path": url,
            "raw_path": url.encode(),
            "method": method,
            "query_string": b"",
            "headers": headers,
            "scheme": "http",
            "server": ("test", 80),
            "client": ("127.0.0.1", 1234),
        }
        sent = []

        async def send(m):
            sent.append(m)

        async def receive():
            return {"type": "http.request", "body": json.dumps(data).encode(), "more_body": False}

        await api.app(scope, receive, send)
        body = json.loads(sent[-1]["body"])
        assert sent[0]["status"] == status, (sent[0]["status"], body)
        assert str(cfg.data_dir) not in str(body)
        return body

    def post(data, route="preview", user="alice", status=200):
        return asyncio.run(call(route, data, user, status))

    def get(route, user="alice", status=200):
        return asyncio.run(call(route, {}, user, status, "GET"))

    assert get("capabilities") == {"owner": True, "full": True}
    assert get("capabilities", "bob") == {"owner": False, "full": True}
    get("capabilities", None, 401)
    with patch("app.radio.jobs.spawn") as spawn:
        spec = {"groups": ["mood"], "count": 3, "include_ids": [0, 1, 999]}
        post(spec, "jobs", "bob", 403)
        jid = post(spec, "jobs", status=202)["id"]
        assert get("jobs/current")["spec"]["include_ids"] == [0, 1]
        post(spec, "jobs", status=409)
        post({}, f"jobs/{jid}/cancel", "bob", 403)
        post({}, f"jobs/{jid}/cancel", status=202)
        assert get(f"jobs/{jid}")["cancel"]
        store.update_job(jid, {}, "cancelled")
        post({}, f"jobs/{jid}/resume", "bob", 403)
        post({}, f"jobs/{jid}/resume", status=202)
        assert get("jobs/current")["state"] == "queued"
        store.update_job(jid, {}, "cancelled")
        assert spawn.call_count == 2
    with patch("importlib.util.find_spec", return_value=None):
        assert not get("capabilities")["full"]
        post(spec, "jobs", status=422)
        post({}, f"jobs/{jid}/resume", status=422)

    args = {"track_ids": [0], "preset": "mood", "profile_id": info["profile_id"], "explain": True}
    post(args, user=None, status=401)
    post(dict(args, user="bob"), status=422)
    post(dict(args, windows=3), status=422)
    post(dict(args, track_ids=[999]), status=422)
    assert "Нет локальных признаков" in str(post(dict(args, track_ids=["1" * 40]), status=422))
    post(dict(args, weights={}), status=422)
    post({"track_ids": [0], "preset": "legacy"}, status=422)
    with patch("app.radio.jobs.launch", side_effect=AssertionError):
        first = post(args)
        assert first["index"]["index_revision"] == coverage(5)["index_revision"]
        assert ids(first) == [1, 2, 3, 4, 5]
        with patch.object(store, "load_feature", side_effect=AssertionError):
            assert post(args) == first
            assert ids(post(dict(args, weights={"valence": {"weight": 70}}))) == ids(first)
        nxt = dict(args, familiarity="new", strictness=100, diversity=0)
        a, b = post(nxt, "next"), post(nxt, "next", "bob")
        assert ids(a) == [3, 4, 5] and ids(b) == [1, 2, 4, 5], (a, b)
        assert a == post(nxt, "next")
        assert post(dict(nxt, context=a["context"]), "next")["reason"] == "quota_unavailable"
        assert a["diagnostics"]["library"] == {"favorite": 1, "heard": 1, "new": 4}
        assert b["diagnostics"]["history_count"] == 1
        assert ids(post(dict(args, common_with={"preset": "clap"}))) == [1, 2, 3]
        write(4, [1.0, 3.0])
        assert ids(post(args))[0] == 4
        Path(rows[4]["path"]).write_bytes(b"changed source")
        assert 4 not in ids(post(args))
        assert not any(
            name in sys.modules
            for name in ("app.radio.worker", "app.radio.features", "torch", "librosa", "onnxruntime")
        )
    with closing(api.connect_db()) as db:
        assert db.execute("SELECT COUNT(*) FROM user_scrobbles").fetchone()[0] == 3
    np.save(cfg.ids_path, np.arange(4))
    np.save(cfg.embeddings_path, np.array([[1.0, 0.0], [-1.0, 0.0], [0.0, 1.0], [2.0, 0.0]]))
    old = {"track_ids": [0], "preset": "legacy", "explain": True}
    legacy = post(old)
    assert ids(legacy) == [3, 2, 1] and legacy["items"][-1]["score"] == -1
    assert ids(post(dict(old, common_with={"preset": "mood"}))) == [3, 2, 1]
    assert ids(post(dict(args, common_with={"preset": "legacy"}))) == [1, 2, 3]
    assert ids(post(old, "next")) == [3, 2, 1]
    for labels, matrix in [
        ([0, 1, 1, 3], np.ones((4, 2))),
        ([0, 1, 2, 5], np.ones((4, 2))),
        ([0, 1, 2, 3], np.zeros((4, 1))),
        ([0, 1, 2, 3], np.full((4, 1), np.nan)),
        ([0, 1, 2, 3], np.ones((3, 1))),
    ]:
        cache.clear()
        np.save(cfg.ids_path, labels)
        np.save(cfg.embeddings_path, matrix)
        post(old, status=422)
    assert ids(post(args))
    cache.clear()


if __name__ == "__main__" and sys.argv[1:] == ["web"]:
    web()
