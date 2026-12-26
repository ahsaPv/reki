import asyncio
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import libtorrent as lt

from app.config import Settings
from app.p2p.sync import NetworkTrackStore
from app.p2p.discovery import Discovery, TTL
from app.p2p.text_search import Search, lookup, snapshot, target
from app.p2p.torrent_client import ALERT_MASK, TorrentClient


def sample(i=1, title="Ёлочка в лесу"):
    return dict(infohash=f"{i:040x}", artist="Артём", title=title, album="The Album",
                duration=142, size=3840000, filename="private.mp3", peers=[("127.0.0.1", 9999)])


class TextIndexTests(unittest.IsolatedAsyncioTestCase):
    async def test_prunes_pages_normalizes_and_checks_full_terms(self):
        records = [sample(i, f"Ночная музыка {i}") for i in range(2, 170)]
        records += [sample(), sample(), sample(201, "ело лоч очк чка")]
        root, items = snapshot(records)
        self.assertEqual(root, snapshot(reversed(records))[0])
        self.assertTrue(all(len(lt.bencode(v)) <= 1000 and k == target(v) for k, v in items.items()))
        self.assertNotIn(b"private.mp3", b"".join(items.values()))
        self.assertNotIn(b"127.0.0.1", b"".join(items.values()))
        reads = []

        async def get(key):
            reads.append(key)
            return items[key]

        hits, partial = await lookup(root, "лочка АРТЕМ, album", get)
        self.assertFalse(partial)
        self.assertEqual([r["infohash"] for r in hits], [sample()["infohash"]])
        self.assertLess(len(reads), len(items))
        self.assertEqual((await lookup(root, "ёлочка", get))[0], hits)
        with self.assertRaises(ValueError):
            await lookup(root, "и ты", get)

    async def test_missing_and_invalid_records_are_not_empty_successes(self):
        root, items = snapshot([sample()])
        async def get(key):
            return items.get(key)
        self.assertEqual(await lookup(bytes(20), "ёлка", get), ([], True))
        items[root] = b"rk1Lle"
        with self.assertRaises(ValueError):
            await lookup(root, "лесу", get)
        bad = b"rk1L" + lt.bencode([[b"x"] * 8])
        items[target(bad)] = bad
        with self.assertRaises(ValueError):
            await lookup(target(bad), "лесу", get)

    def test_trackerless_settings_and_cached_torrent(self):
        with patch.dict(os.environ, {"REKI_DHT_SEARCH": "read", "CATALOG_PROVIDER": "p2p",
                                     "STORAGE_PROVIDER": "p2p", "REKI_TRACKER_URL": "http://example.org"}):
            settings = Settings()
            self.assertEqual((settings.tracker_url, settings.p2p_bt_tracker), ("", ""))
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "music.mp3"
            path.write_bytes(bytes(1024))
            client = TorrentClient(bt_tracker="http://example.org/announce")
            ih, meta = client._build_torrent(str(path))
            path.write_bytes(lt.bencode(meta))
            self.assertTrue(list(lt.torrent_info(meta).trackers()))
            clean = TorrentClient()._read_metainfo(path)
            self.assertEqual(str(clean.info_hash()), ih)
            self.assertFalse(list(clean.trackers()))

    async def test_late_page_cached_without_a_waiter(self):
        search = Search(None)
        root, items = snapshot([sample()])
        search._resolve(("get", root.hex()), b"wrong")
        self.assertNotIn(root, search.cache)
        search._resolve(("get", root.hex()), items[root])
        self.assertEqual(await search.get(root), items[root])

    async def test_auto_search_merges_libraries_without_duplicate_reads(self):
        search = Search(None, directory=".")
        pages = {}
        self.assertEqual(await search.find("лесу"), ([], True, 0))
        for i in (2, 3):
            root, items = snapshot([sample(), sample(i)])
            pages.update(items)
            search.discovery.observe(b"Reki/1.0 (library=" + root.hex().encode() + b")", time.monotonic())
        search.cache.update(pages)
        hits, partial, count = await search.find("лесу")
        self.assertEqual((len(hits), partial, count), (3, False, 2))
        bad = b"unrelated data"
        search.cache[target(bad)] = bad
        search.discovery.seen[target(bad)] = time.monotonic()
        hits, partial, count = await search.find("лесу")
        self.assertEqual((len(hits), partial, count), (3, True, 3))

    def test_expiry_and_own_root(self):
        d = Discovery(None, ".")
        agent = b"Reki/1.0 (library=" + b"a"*40 + b")"
        d.observe(agent, time.monotonic() - TTL - 1)
        self.assertFalse(d.roots())
        d.own = bytes.fromhex("a"*40)
        d.observe(agent, time.monotonic())
        d.observe(agent + b"bad", time.monotonic())
        self.assertFalse(d.roots())

    def test_only_public_directory_peers_are_dialed(self):
        discovery = Discovery(None, ".")
        discovery.handle = Mock()
        discovery.peers([("127.0.0.1", 6881), ("192.168.1.1", 6881), ("::1", 6881),
                         ("8.8.8.8", 80), ("1.1.1.1", 6881), ("1.1.1.1", 6882)])
        # Two listeners behind one NAT may have different ports on the same IP.
        self.assertEqual([call.args[0] for call in discovery.handle.connect_peer.call_args_list],
                         [("1.1.1.1", 6881), ("1.1.1.1", 6882)])

    async def test_native_bep44_across_isolated_nodes(self):
        # No public bootstrap, no trackers, no discovery outside loopback.
        def node():
            return lt.session(dict(listen_interfaces="127.0.0.1:0", dht_bootstrap_nodes="",
                enable_lsd=False, enable_upnp=False, enable_natpmp=False,
                dht_restrict_routing_ips=False, dht_restrict_search_ips=False,
                dht_enforce_node_id=False, dht_ignore_dark_internet=False,
                alert_mask=ALERT_MASK))
        middle = node()
        writer, reader = Search(node()), Search(node())
        for client in (writer, reader):
            client.session.add_dht_node(("127.0.0.1", middle.listen_port()))

        async def pump():
            while True:
                middle.pop_alerts()
                for client in (writer, reader):
                    for event in client.session.pop_alerts():
                        client.alert(event)
                await asyncio.sleep(.02)

        task = asyncio.create_task(pump())
        try:
            await asyncio.sleep(1)
            self.assertIsNone(await reader.get(bytes(20)))
            root, items = snapshot([sample()] + [sample(i, "Other track") for i in range(2, 19)])
            self.assertGreater(len(items), 1)
            for key, data in items.items():
                self.assertGreater(await writer.request(key, data), 0)
            with tempfile.TemporaryDirectory() as work:
                writer.discovery = Discovery(writer.session, work, loopback=True)
                reader.discovery = Discovery(reader.session, work, loopback=True)
                writer.discovery.tick(None, False)
                writer.discovery.tick(root, True)
                await asyncio.sleep(1)
                reader.discovery.tick(None, True)
                for _ in range(60):
                    await asyncio.sleep(.1)
                    reader.discovery.tick(None, True)
                    if reader.roots():
                        break
                self.assertEqual(reader.roots(), [root])
                hits, partial, count = await reader.find("артем елоч")
                self.assertEqual(count, 1)
            self.assertFalse(partial)
            self.assertEqual([h["title"] for h in hits], ["Ёлочка в лесу"])
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "hits.json"
                store = NetworkTrackStore(path)
                store.add_search_hits(hits)
                self.assertEqual(NetworkTrackStore(path).get(sample()["infohash"])["peers"], [])
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            for s in (middle, writer.session, reader.session):
                s.pause()
