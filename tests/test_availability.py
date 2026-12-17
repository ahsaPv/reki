import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import tracker
from app.p2p.sync import NetworkTrackStore
from app.p2p.torrent_client import TorrentClient
from app.providers.storage import P2PStorageProvider
from app.streaming import byte_range, stream_bytes


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    def test_tracker_leases_and_saved_metadata(self):
        ih = "a"*40
        req = SimpleNamespace(client=SimpleNamespace(host="192.168.1.1"))
        with tempfile.TemporaryDirectory() as folder, patch("tracker.time") as clock, \
                patch.multiple(tracker, _tracks={}, _peers={}, _inventory={}, _last_seen={}):
            path = Path(folder)/"index.json"
            store = NetworkTrackStore(path)

            def push(node, present=True):
                records = [{"infohash": ih, "title": "Song"}]*2 if present else []
                tracker.post_manifest(tracker.ManifestIn(peer_id=node, interval=5, tracks=records), req)

            clock.time.return_value = 100
            push("A")
            push("B")
            self.assertEqual(tracker.get_manifest()[0]["sources"], 2)
            push("A", False)
            self.assertEqual(tracker.get_manifest()[0]["sources"], 1)
            clock.time.return_value = 121
            store.replace_from_tracker(tracker.get_manifest(), set())
            self.assertEqual(store.get(ih)["sources"], 0)
            self.assertEqual(store.get(ih)["last_seen"], 100)
            self.assertEqual(tracker.get_nodes()["count"], 0)
            store = NetworkTrackStore(path)
            store.replace_from_tracker([], set())
            self.assertEqual(store.get(ih)["title"], "Song")
            push("B")
            store.replace_from_tracker(tracker.get_manifest(), set())
            self.assertEqual(store.get(ih)["sources"], 1)
            self.assertEqual(store.get(ih)["last_seen"], 121)

    def test_ranges(self):
        for h, expected in [("0-0", (0,0)), ("4-", (4,9)), ("-3", (7,9)),
                            ("-30", (0,9)), ("7-99", (7,9))]:
            self.assertEqual(byte_range("bytes="+h, 10), (*expected, True))
        for h in ("-", "-0", "7-2", "10-", "3-4-5", "x-y"):
            with self.assertRaises(ValueError):
                byte_range("bytes="+h, 10)
        self.assertEqual(byte_range("bytes=1-2,4-5", 10), (0,9,False))

    async def test_short_read_and_missing_source(self):
        req = SimpleNamespace(headers={"range":"bytes=-3"})
        storage = Mock()
        storage.read_file_range = AsyncMock(side_effect=[None, (b"x",7,9), (b"abc",7,9)])
        for expected in [503,503,206]:
            response = await stream_bytes(req, storage, 0, 10, "audio/mpeg")
            self.assertEqual(response.status_code, expected)
        self.assertEqual(response.headers["Content-Range"], "bytes 7-9/10")
        self.assertEqual([x async for x in response.body_iterator], [b"abc"])
        req.headers["range"] = "bytes=10-"
        response = await stream_bytes(req, storage, 0, 10, "audio/mpeg")
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response.headers["Content-Range"], "bytes */10")

    async def test_recover_stalled_range(self):
        ih = "b"*40
        client, sync, cache = Mock(), Mock(), Mock()
        client.wait_for_range = AsyncMock(side_effect=[False, True])
        client.torrent_size.return_value = 4
        sync.fetch_live_peers.return_value = [("1.1.1.1", 15000)]
        storage = P2PStorageProvider(None, client, sync, cache, ".")
        with tempfile.TemporaryDirectory() as folder:
            cache.get.return_value = Path(folder)/"test.wav"
            cache.get.return_value.write_bytes(b"abcd")
            self.assertEqual(await storage.read_file_range(ih, 1, 2), (b"bc",1,2))
            await asyncio.gather(*storage._bg_tasks)
        client.resume_peers.assert_called_once_with(ih, stalled=True)
        client.attach_peers_to.assert_called_once_with(ih, sync.fetch_live_peers.return_value)
        self.assertEqual(sum(call.kwargs["timeout"] for call in client.wait_for_range.await_args_list), 12)

    def test_retry_does_not_cancel_connecting_relay(self):
        from app.p2p.relay import Relay
        relay = Relay(Mock(), "https://example.org")
        relay.url = "wss://example.org/relay/"
        ih = "a"*40
        task = relay.downloads[ih] = Mock()
        task.done.return_value = False
        relay.request(ih, Mock(), retry=True)
        task.cancel.assert_not_called()

    def test_route_requires_payload(self):
        client = TorrentClient()
        ih = "c"*40
        handle = client._handles[ih] = Mock()
        peer = SimpleNamespace(ip=("1.1.1.1", 10100), down_speed=1, total_download=0, flags=0)
        handle.get_peer_info.return_value = [peer]
        client.relay = SimpleNamespace(bridges={}, punch_targets={})
        self.assertIsNone(client.connection_type(ih))
        peer.total_download = 50
        self.assertEqual(client.connection_type(ih), "Direct")
        client.relay.punch_targets[ih] = peer.ip
        self.assertEqual(client.connection_type(ih), "Hole Punch")
        client.relay.bridges[ih] = peer.ip
        self.assertEqual(client.connection_type(ih), "Relay")
