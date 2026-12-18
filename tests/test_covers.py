import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import libtorrent as lt
from PIL import Image

import tracker
from app.cover_id import valid_cover
from app.p2p.covers import Covers, descriptor
from app.p2p.sync import _norm_record
from app.p2p.torrent_client import TorrentClient
from app.p2p.ports import automatic_port
from app.providers.storage import P2PStorageProvider


class CoverTests(unittest.IsolatedAsyncioTestCase):
    def test_descriptor_bounds(self):
        for value in (None, {}, "../test.jpg", "a"*40+":0", "b"*40+":65537"):
            self.assertIsNone(valid_cover(value))
        ref = "c"*40+":65536"
        self.assertEqual(valid_cover(ref), ref)

    async def test_album_without_audio_transfer(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            audio = root / "song.mp3"
            audio.touch()
            Image.new("RGB", (800, 600), "blue").save(root/"cover.png")
            seed, player = TorrentClient(), TorrentClient()
            try:
                for client in (seed, player):
                    client._session = lt.session(dict(listen_interfaces=f"127.0.0.1:{automatic_port('127.0.0.1')}",
                        enable_upnp=False, enable_natpmp=False, enable_dht=False, enable_lsd=False))
                records = [{"infohash": c*40} for c in "ab"]
                source = Covers(seed, root/"seed")
                await source.publish(records, {r["infohash"]: audio for r in records})
                self.assertEqual(len(source.handles), 1)
                self.assertEqual(records[0]["cover"], records[1]["cover"])
                record = _norm_record(tracker._normalize_record(records[0]))
                sync = Mock()
                sync.store.get.return_value = record
                sync.other_peers.return_value = [("127.0.0.1", seed.session_port())]
                sync.covers = Covers(player, root/"player")
                storage = P2PStorageProvider(None, player, sync, None, root)
                first, second = await asyncio.gather(*(storage.read_cover(record["infohash"]) for _ in range(2)))
                self.assertEqual(first, second)
                self.assertEqual(first[1], "image/jpeg")
                self.assertEqual(descriptor(first[0]), record["cover"])
                self.assertEqual(len(player._handles), 0)
                self.assertEqual(len(player.cover_handles), 1)
                self.assertEqual(await sync.covers.get(record["cover"], []), first)
                player.resolved_listen_interface = "127.0.0.1"
                other = Covers(player, root/"lan")
                self.assertEqual(await other.get(record["cover"], sync.other_peers()), first)
                self.assertFalse(other.handles)
                self.assertIsNone(sync.covers._cached(descriptor(b"not an image")))
            finally:
                seed.stop()
                player.stop()
