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
    def test_stalled_reads_retry_only_the_requested_torrent(self):
        client = TorrentClient()
        handle = Mock()
        client._handles = {"a": handle, "b": Mock()}
        handle.status.return_value.num_peers = 0
        with patch("app.p2p.torrent_client.time.monotonic", side_effect=[10, 11, 41]):
            client.resume_peers("a", stalled=True)
            client.resume_peers("A", stalled=True)
            handle.force_dht_announce.assert_called_once()
            client.resume_peers("a", stalled=True)
            handle.status.return_value.num_peers = 1
            handle.status.return_value.download_payload_rate = 100
            client.resume_peers("a", stalled=True)
        self.assertEqual(handle.force_dht_announce.call_count, 2)
        client._handles["b"].force_dht_announce.assert_not_called()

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
        cache.next_check = cache.next_retry = 0
        with patch("app.p2p.dht.snapshot", return_value={}):
            cache.maintain(session)
            cache.maintain(session)
            self.assertEqual(session.add_dht_node.call_count, len(ROUTERS))
            session.add_torrent.assert_not_called()

    def test_only_empty_dht_is_restarted(self):
        session = Mock()
        session.status.return_value.dht_nodes = 0
        with patch("app.p2p.dht.time.monotonic") as clock, patch("app.p2p.dht.snapshot") as snapshot:
            clock.return_value = 0
            cache = RoutingCache(None)
            snapshot.return_value = {}
            for now in range(0, 130, 10):
                clock.return_value = now
                cache.maintain(session)
            self.assertEqual(cache.restarts, 1)
            self.assertEqual([x.args[0] for x in session.apply_settings.call_args_list],
                             [{"enable_dht": False}, {"enable_dht": True}])
            session.status.return_value.dht_nodes = 5
            clock.return_value = 300
            cache.maintain(session)
            session.status.return_value.dht_nodes = 0
            snapshot.return_value = {b"nodes6": [bytes(18)]}
            clock.return_value = 400
            cache.maintain(session)
            self.assertEqual(cache.restarts, 1)
            snapshot.return_value = {b"nodes": [bytes(6)] * 8}
            clock.return_value = 410
            cache.maintain(session)
            self.assertEqual(cache.backoff, 15)
            self.assertEqual(cache.counts, (8, 0))

    def test_retry_uses_cached_routes_when_dns_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = RoutingCache(Path(directory) / "routes")
            cache.save({b"nodes": [bytes([1, 1, 1, 1, 26, 225])]})
            session = Mock()
            cache.next_retry = cache.next_check = 0
            with patch("app.p2p.dht.snapshot", return_value={}):
                cache.maintain(session)
                cache.maintain(session, closing=True)
            session.add_dht_node.assert_any_call(("1.1.1.1", 6881))
            self.assertEqual(cache.retries, 1)
            self.assertTrue(cache.load())

    def test_sparse_startup_preserves_and_rotates_last_good_routes(self):
        with tempfile.TemporaryDirectory() as directory:
            cache = RoutingCache(Path(directory) / "routes")
            nodes = [bytes([1, 1, 1, i, 26, 225]) for i in range(1, 17)]
            cache.save({b"nodes": nodes})
            cache.save({b"nodes": nodes[:2]})
            self.assertEqual(cache.load()[b"nodes"], nodes)
            session = Mock()
            cache.next_retry = 0
            with patch("app.p2p.dht.ROUTERS", ()):
                cache._recover(session, 1)
                cache._recover(session, 31)
            self.assertEqual(len(set(c.args[0] for c in session.add_dht_node.call_args_list)), 16)

    def test_explicitly_disabled_dht_is_left_alone(self):
        session = Mock()
        session.get_settings.return_value = {"enable_dht": False}
        cache = RoutingCache(None)
        cache.next_retry = cache.next_restart = 0
        cache._recover(session, 1)
        session.apply_settings.assert_not_called()
        session.add_dht_node.assert_not_called()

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
