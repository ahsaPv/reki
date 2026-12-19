import asyncio
import base64
import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from importlib.util import find_spec
import merge
import scan_library
from app.library_index import fingerprints
from app.track_ids import parse_id, restore_id, store_id


class CriticalTests(unittest.TestCase):
    def test_numeric_hash_and_zero(self):
        for value in (0, 7, "0"*40, "1e20" + "0"*36, "12af"*10):
            self.assertEqual(value, restore_id(store_id(value)))
        for bad in (None, True, 2.5, -1, "123abc", "x"*40):
            with self.assertRaises(ValueError):
                parse_id(bad)

    def test_api_in_clean_process(self):
        # API imports initialize the schema. Keep every write in the test directory.
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, REKI_BASE_DIR=d, REKI_DB_PATH=str(Path(d)/"app.db"),
                       STORAGE_PROVIDER="local", CATALOG_PROVIDER="local", REKI_HOLEPUNCH="0",
                       REKI_RELAY_KEY="", SUBSONIC_USERNAME="alice", SUBSONIC_PASSWORD="test-account")
            subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "web"],
                           env=env, check=True, timeout=30)

    def test_lite_catalog(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with wave.open(str(root / "test.wav"), "wb") as w:
                w.setparams((1, 2, 8000, 0, "NONE", ""))
                w.writeframes(bytes(800))
            manifest = str(root / "manifest.csv")
            with patch.object(sys, "argv", ["scan", "--root", d, "--out", manifest]):
                scan_library.main()
            with patch.dict(sys.modules, {"numpy": None}), patch.object(
                    sys, "argv", ["merge", "--manifest", manifest, "--lite", "--out-dir", d]):
                merge.main()
            conn = sqlite3.connect(root / "tracks.db")
            try:
                self.assertEqual(conn.execute("SELECT id, has_embedding FROM tracks").fetchall(), [(0, 0)])
            finally:
                conn.close()
            self.assertFalse((root / "embeddings.npy").exists())

    @unittest.skipUnless(find_spec("numpy"), "ML only")
    def test_rescan_merge_and_rejection(self):
        import numpy as np
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            manifest = root / "manifest.csv"
            chunk = root / "vectors.npz"

            def scan():
                with patch.object(sys, "argv", ["scan", "--root", d, "--out", str(manifest)]):
                    scan_library.main()
                with manifest.open(encoding="utf-8") as src:
                    return list(csv.DictReader(src))

            def write_chunk(rows):
                keys = fingerprints(rows)
                np.savez(chunk, ids=np.array(list(keys)), embeddings=np.ones((len(keys), 3)),
                         fingerprints=np.array(list(keys.values())))

            def publish():
                with patch.object(sys, "argv", ["merge", "--manifest", str(manifest),
                                                "--chunks", str(chunk), "--out-dir", d]):
                    merge.main()

            def create(name):
                with wave.open(str(root/name), "wb") as w:
                    w.setparams((1, 2, 8000, 0, "NONE", ""))
                    w.writeframes(bytes(800))

            create("z.wav")
            write_chunk(scan())
            publish()
            create("a.wav")
            rows = scan()
            self.assertEqual([r["id"] for r in rows], ["1", "0"])
            write_chunk(rows)
            publish()
            (root/"z.wav").unlink()
            write_chunk(scan())
            publish()
            create("b.wav")
            rows = scan()
            self.assertEqual([r["id"] for r in rows], ["1", "2"])
            write_chunk(rows)
            publish()
            before = (root/"ids.npy").read_bytes()
            rows[0]["id"], rows[1]["id"] = rows[1]["id"], rows[0]["id"]
            with manifest.open("w", newline="", encoding="utf-8") as f:
                out = csv.DictWriter(f, fieldnames=rows[0].keys())
                out.writeheader()
                out.writerows(rows)
            with self.assertRaises(ValueError):
                publish()
            write_chunk(rows)
            with self.assertRaises(ValueError):
                publish()
            self.assertEqual(before, (root/"ids.npy").read_bytes())
            conn = sqlite3.connect(root/"tracks.db")
            self.assertEqual(conn.execute("SELECT id FROM tracks ORDER BY id").fetchall(), [(1,), (2,)])
            conn.close()


async def web():
    import api
    from app.models.track import TrackMetadata
    from app.subsonic.auth import _authenticate

    class Catalog:
        async def get_by_id(self, tid):
            return TrackMetadata(tid, "Song", "Artist", "test.wav")

    api.app.dependency_overrides[api.get_catalog] = Catalog
    with api.connect_db() as conn:
        conn.execute("INSERT INTO app_users(username,password) VALUES ('bob','admin')")
    conn.close()
    assert not _authenticate("bob", "admin", None, None, False)

    encoded = "enc:" + b"test-account".hex()
    assert _authenticate("alice", encoded, None, None)
    assert not _authenticate("alice", encoded, None, None, subsonic=False)

    async def call(path, body=None, auth=True, origin=None):
        headers = [(b"host", b"test"), (b"x-user", b"bob"), (b"content-type", b"application/json")]
        if auth:
            headers.append((b"authorization", b"Basic " + base64.b64encode(b"alice:test-account")))
        if origin:
            headers.append((b"origin", origin))
        url, _, query = path.partition("?")
        scope = dict(type="http", asgi={"version":"3.0"}, path=url, raw_path=url.encode(),
                     method="GET" if body is None else "POST", query_string=query.encode(),
                     headers=headers, scheme="http", server=("test", 80), client=("192.168.1.2", 1234))
        sent = []

        async def send(msg):
            sent.append(msg)

        async def receive():
            return {"type":"http.request", "body":json.dumps(body).encode(), "more_body":False}

        await api.app(scope, receive, send)
        return sent[0]["status"], json.loads(sent[-1]["body"])

    for path in ("/", "/tracks", "/stream/0", "/api/p2p/status", "/static/network.html"):
        assert (await call(path, auth=False))[0] == 401
    assert (await call("/me"))[1] == {"username":"alice"}
    assert (await call("/history", {"track_id":0}, origin=b"https://foreign.test"))[0] == 403
    assert (await call("/favorites", {"track_id":"12bad"}))[0] == 422
    ih = "1" * 40
    for tid in (0, ih, 0):
        for path in ("/history", "/favorites", "/now-playing"):
            assert (await call(path, {"track_id":tid}))[0] == 200
        assert (await call("/now-playing"))[1]["track"]["id"] == tid
    assert [t["id"] for t in (await call("/history"))[1]] == [0, ih]
    assert {t["id"] for t in (await call("/favorites"))[1]} == {0, ih}
    args = "?u=alice&p=test-account&f=json"
    for endpoint in ("ping", "ping.view", "createPlaylist"):
        suffix = "&name=Mix&songId=0&songId=" + ih if endpoint == "createPlaylist" else ""
        code, result = await call("/rest/"+endpoint+args+suffix, auth=False)
        assert result["subsonic-response"]["status"] == "ok", result
    assert result["subsonic-response"]["playlist"]["owner"] == "alice"
    assert api.userdata.list_playlists("alice")[0]["owner"] == "alice"
    assert api.userdata.get_playlist(1, "alice")["track_ids"] == [0, ih]
    assert api.userdata.get_playlist(1, "bob") is None
    assert api.userdata.list_playlists("bob") == []
    from app.p2p.runtime import get_runtime
    runtime = get_runtime()
    from app.p2p.text_search import Search, snapshot
    from app.providers.catalog import P2PCatalogProvider
    search_url = "/api/p2p/search"
    assert (await call(search_url, auth=False))[0] == 401
    assert (await call(search_url))[1] == {"status": "off"}
    root, items = snapshot([dict(infohash="a"*40, artist="Тест", title="Ёлочка", album="Demo")])
    index = Search(None)
    index.cache.update(items)
    with patch.object(api.settings, "dht_search", "read"), patch.object(runtime.client, "search", index):
        api.app.dependency_overrides[api.get_catalog] = lambda: P2PCatalogProvider(store=runtime.sync.store)
        code, result = await call(search_url, {"q": "тест"})
        assert code == 200 and result["searched"] == 0 and result["partial"]
        with patch.object(index, "roots", return_value=[root]):
            assert (await call(search_url))[1]["libraries"] == 1
            code, result = await call(search_url, {"q": "ТЕСТ елоч"})
            assert code == 200 and result["searched"] == 1 and result["tracks"][0]["id"] == "a"*40
        assert (await call(search_url, {"root": "bad", "q": "тест"}))[0] == 422
        code, result = await call(search_url, {"root": root.hex(), "q": "ТЕСТ елоч"})
        assert code == 200 and not result["partial"] and result["tracks"][0]["id"] == "a"*40, result
        assert runtime.sync.store.get("a"*40)["title"] == "Ёлочка"
        api.app.dependency_overrides[api.get_catalog] = Catalog
    with patch.object(api.settings, "storage_provider", "p2p"):
        runtime.sync.last_sync = api.time.time()
        record = {"infohash": ih, "title": "Song", "sources": 0, "last_seen": 100}
        runtime.sync.store.replace_from_tracker([record], set())
        assert (await call("/availability", [ih]))[1][ih]["state"] == "offline"
        assert api.userdata.get_playlist(1, "alice")["track_ids"] == [0, ih]
        assert ih in {t["id"] for t in (await call("/favorites"))[1]}
        record["sources"] = 1
        runtime.sync.store.replace_from_tracker([record], set())
        assert (await call("/availability", [ih]))[1][ih]["state"] == "online"
        runtime.sync.last_sync = None
        assert (await call("/availability", [ih]))[1][ih]["state"] == "unknown"


if __name__ == "__main__" and sys.argv[1:] == ["web"]:
    asyncio.run(web())
