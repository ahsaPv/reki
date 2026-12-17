import os
import secrets
import unittest
from unittest.mock import AsyncMock, Mock, patch

import libtorrent as lt

import tracker
from app.p2p import relay_tracker
from app.p2p.relay import Relay
from app.p2p.torrent_client import TorrentClient
from app.providers.storage import P2PStorageProvider


class PunchTests(unittest.IsolatedAsyncioTestCase):
    def test_manifest_without_announce_ip(self):
        msg = tracker.ManifestIn(peer_id="node", ip=None, port=6881)
        request = Mock()
        request.client.host = "8.8.8.8"
        self.assertEqual(tracker._endpoint(msg, request), ("8.8.8.8", 6881))

    def test_hybrid_hashes(self):
        client = TorrentClient()
        v1, v2 = "a" * 40, "b" * 64
        record = {"v1": v1, "v2": v2}
        magnet = client._magnet(v2[:40], record)
        hashes = lt.parse_magnet_uri(magnet).info_hashes
        self.assertEqual(str(hashes.v1), v1)
        self.assertEqual(str(hashes.v2), v2)
        self.assertEqual(client._magnet("c" * 40, record), client._magnet("c" * 40))

    async def test_control_only_pairs_observed_hosts(self):
        ih = "a" * 40
        seed, player = AsyncMock(), AsyncMock()
        key = secrets.token_hex(32)
        player.headers = {"authorization": "Bearer " + key}
        player.client.host = "1.1.1.1"
        seed.client.host = "8.8.8.8"
        seed.query_params = {"utp": "18882"}
        player.query_params = {"utp": "1"}
        with patch.dict(os.environ, REKI_RELAY_KEY=key, REKI_RELAY_DATA="0"), \
                patch.dict(relay_tracker._sources, {ih: {seed}}):
            await relay_tracker.download(player, ih, 18881)
        req = seed.send_json.await_args.args[0]
        self.assertEqual((req["host"], req["port"]), ("1.1.1.1", 18881))
        self.assertFalse(req["forward"])
        player.send_json.assert_awaited_once_with(dict(punch=True, host="8.8.8.8", port=18882))
        self.assertFalse(relay_tracker._pending)
        player.send_bytes.assert_not_called()

    async def test_seeder_only_dials_when_forwarding_disabled(self):
        client = Mock()
        with patch.dict(os.environ, REKI_RELAY_KEY=secrets.token_hex(32),
                        REKI_HOLEPUNCH="1", REKI_RELAY_DATA="0"):
            relay = Relay(client, "https://example.org")
        self.assertIs(client.outgoing_utp, True)
        with patch.object(relay, "_open") as opened:
            await relay._serve(dict(ih="a"*40, port=18881, host="1.1.1.1", punch=True))
            opened.assert_not_called()
        client.attach_peers_to.assert_called_once_with("a"*40, [("1.1.1.1", 18881)])

    async def test_orphaned_partial_file_is_rechecked(self):
        client, cache, sync = Mock(), Mock(), Mock()
        client.has_torrent.return_value = False
        client.is_complete.return_value = False
        client.download = AsyncMock(return_value="checked.wav")
        cache.get.return_value = "incomplete.wav"
        cache.register_downloaded.return_value = "checked.wav"
        storage = P2PStorageProvider(None, client, sync, cache, ".")
        ih = "d"*40
        self.assertFalse(await storage.is_available_locally(ih))
        self.assertEqual(await storage._ensure_remote(ih), "checked.wav")
        client.download.assert_awaited_once()
