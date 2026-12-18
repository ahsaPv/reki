import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import libtorrent as lt

from app.p2p.dht import ROUTERS, RoutingCache, contacts
from app.p2p.torrent_client import TorrentClient
from diagnostics.dht_pair import Announcements, metainfo


class RoutingTests(unittest.TestCase):
    def test_only_public_contacts_round_trip(self):
        public = bytes([1, 1, 1, 1, 26, 225])
        state = contacts({b"nodes": [b"", public, public, public[:4] + bytes(2),
                                     bytes([127, 0, 0, 1, 1, 1]), bytes([192, 168, 1, 1, 1, 1])],
                          b"settings": {}, b"node-id": b"private"})
        self.assertEqual(state, {b"nodes": [public]})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "routes"
            cache = RoutingCache(path)
            path.write_bytes(b"corrupt")
            self.assertEqual(cache.load(), {})
            cache.save(state)
            cache.save({})
            self.assertEqual(cache.load(), state)
            params = lt.read_session_params({b"dht state": cache.load()})
            self.assertEqual(contacts(lt.write_session_params(params)[b"dht state"]), state)

    def test_empty_session_retries_with_backoff(self):
        session = Mock()
        cache = RoutingCache(None)
        cache.next_check = 0
        with patch("app.p2p.dht.snapshot", return_value={}):
            cache.maintain(session)
            cache.maintain(session)
            self.assertEqual(session.add_dht_node.call_count, len(ROUTERS))
            session.add_torrent.assert_not_called()

    def test_trackerless_interface(self):
        client = TorrentClient()
        with patch.object(client, "_default_route_interface", return_value="192.168.10.2"):
            self.assertEqual(client._resolve_outgoing_interface(), "192.168.10.2")
        with patch.object(client, "_default_route_interface", side_effect=OSError):
            self.assertEqual(client._resolve_outgoing_interface(), "")

    def test_trackerless_metainfo_has_no_peer_hint(self):
        client = TorrentClient()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sample"
            path.write_bytes(bytes(1024))
            ih, _ = client._build_torrent(str(path))
            output = path.with_suffix(".json")
            trace = Announcements()
            trace.nodes[ih] = {("1.1.1.1", 1000): None, ("8.8.8.8", 2000): None}
            trace.export(output, [ih])
            self.assertFalse(output.exists())
            trace.own.add("1.1.1.1")
            trace.export(output, [ih])
            exported = json.loads(output.read_text())
            self.assertEqual(exported, {ih: [["8.8.8.8", 2000]]})
            _, info = metainfo(client, path, exported)
            self.assertEqual(str(info.info_hash()), ih)
            self.assertEqual(list(info.trackers()), [])
            with self.assertRaises(ValueError):
                metainfo(client, path, {ih: [["127.0.0.1", 7000]]})
