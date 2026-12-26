import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import libtorrent as lt

from app.p2p.dht import ROUTERS, Bootstrap, RoutingCache, contacts
from app.p2p.local_bootstrap import referrals, sibling_port
from app.p2p.torrent_client import TorrentClient
from diagnostics.dht_pair import Announcements, metainfo


class RoutingTests(unittest.TestCase):
    def test_only_local_sibling_can_offer_routes(self):
        interface = "192.168.10.2"
        packet = b"BT-SEARCH * HTTP/1.1\r\nPort: 51234\r\n\r\n"
        self.assertEqual(sibling_port(packet, interface, interface, 6881), 51234)
        self.assertIsNone(sibling_port(packet, "192.168.10.3", interface, 6881))
        self.assertIsNone(sibling_port(packet, interface, interface, 51234))
        self.assertIsNone(sibling_port(packet.replace(b"51234", b"80"), interface, interface, 6881))
        self.assertIsNone(sibling_port(b"Port: 51234\r\n", interface, interface, 6881))

    def test_local_referrals_are_public_and_match_the_transaction(self):
        nodes = bytes(20) + bytes([1, 1, 1, 1, 26, 225])
        nodes += bytes(20) + bytes([192, 168, 1, 2, 26, 225])
        reply = lt.bencode({b"t": b"test", b"y": b"r", b"r": {b"nodes": nodes}})
        self.assertEqual(referrals(reply, b"test"), [("1.1.1.1", 6881)])
        self.assertEqual(referrals(reply, b"fake"), [])
        self.assertEqual(referrals(b"junk", b"test"), [])

    def test_dual_stack_one_port_and_both_outgoing_families(self):
        client = TorrentClient(listen_port=0)
        with patch("app.p2p.torrent_client.socket.has_ipv6", True), \
                patch.object(client, "_resolve_outgoing_interface", return_value="127.0.0.1"), \
                patch("app.p2p.torrent_client.lt.session") as session, \
                patch.object(client, "_pump_alerts"):
            client.start()
            settings = session.call_args.args[0]
            v4, v6 = settings["listen_interfaces"].split(",")
            self.assertNotEqual(v4.rsplit(":", 1)[1], "0")
            self.assertEqual(v4.rsplit(":", 1)[1], v6.rsplit(":", 1)[1])
            self.assertNotIn("outgoing_interfaces", settings)
            self.assertTrue(settings["alert_mask"] & int(lt.alert.category_t.dht_operation_notification))
            client.stop()

    def test_mixed_family_state(self):
        v4 = bytes([1, 1, 1, 1, 26, 225])
        v6 = bytes.fromhex("260647004700000000000000000011111ae1")
        self.assertEqual(contacts({b"nodes": [v4, v6], b"nodes6": [v6]}),
                         {b"nodes": [v4], b"nodes6": [v6]})

    def test_referrals_are_not_peer_addresses(self):
        bootstrap = Bootstrap()
        session = Mock()
        session.get_settings.return_value = {"alert_mask": 1}
        nodes = b"".join(bytes(20) + bytes([1, 1, 1, i, 26, 225]) for i in range(1, 7))
        nodes += bytes(20) + bytes([127, 0, 0, 1, 1, 1])
        bootstrap.external.add("1.1.1.1")
        bootstrap.learn(nodes)
        bootstrap.learn(nodes)
        self.assertEqual(len(bootstrap.pending), 5)
        bootstrap.next_live = float("inf")
        bootstrap.advance(session, (0, 2))
        bootstrap.advance(session, (0, 2))
        self.assertEqual(session.add_dht_node.call_count, 4)
        session.connect_peer.assert_not_called()

    def test_require_matching_transaction_and_endpoint(self):
        bootstrap = Bootstrap()
        bootstrap.collecting = True
        class Packet:
            def __init__(self, marker, body):
                self.marker = marker
                self.pkt_buf = lt.bencode(body)

            def __str__(self):
                return self.marker + " { ... }"

        query = {b"t": b"x", b"y": b"q", b"q": b"find_node"}
        response = {b"t": b"x", b"y": b"r", b"r": {b"nodes": bytes(20) + bytes([1,1,1,1,26,225])}}
        with patch("app.p2p.dht.lt.dht_pkt_alert", Packet):
            bootstrap.receive(Packet("==> [[2001:db8::1]:6881]", query))
            bootstrap.receive(Packet("<== [[2001:db8::2]:6881]", response))
            bootstrap.receive(Packet("<== [[2001:db8::1]:6881]", {**response, b"t": b"z"}))
            self.assertFalse(bootstrap.pending)
            bootstrap.receive(Packet("<== [[2001:db8::1]:6881]", response))
            self.assertEqual(list(bootstrap.pending), [("1.1.1.1", 6881)])

    def test_export_closest_live_contacts_preserves_info_section(self):
        client = TorrentClient()
        client.bootstrap.external.add("1.1.1.1")
        nodes = [dict(nid=f"{i:040x}", endpoint=(f"1.1.1.{i}", 6881)) for i in range(1, 13)]
        client.bootstrap.update_live("id", nodes)
        self.assertEqual(client.bootstrap.closest("0"*40)[0], [b"1.1.1.2", 6881])
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "sample"
            path.write_bytes(bytes(1024))
            ih, meta = client._build_torrent(str(path))
            self.assertEqual(len(meta[b"nodes"]), 8)
            self.assertNotIn(b"announce", meta)
            client._handles[ih] = Mock()
            client._handles[ih].torrent_file.return_value = lt.torrent_info(meta)
            saved = lt.bdecode(client.export_metainfo(ih))
            self.assertEqual(saved, {k: meta[k] for k in (b"nodes", b"info")})
            received = lt.torrent_info(saved)
            self.assertEqual(str(received.info_hash()), ih)
            self.assertEqual(list(received.nodes()), [(host.decode(), port)
                                                      for host, port in meta[b"nodes"]])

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

    def test_unconfirmed_ipv4_routes_do_not_stop_bootstrap(self):
        session = Mock()
        state = {b"nodes": [bytes(6)] * 8, b"nodes6": [bytes(18)]}
        cache = RoutingCache(None)
        with patch("app.p2p.dht.snapshot", return_value=state):
            cache.next_check = cache.next_retry = 0
            cache.maintain(session, live4=0)
            self.assertEqual(cache.retries, 1)
            cache.next_check = cache.next_retry = 0
            cache.maintain(session, live4=8)
            self.assertEqual(cache.retries, 1)
            self.assertEqual(cache.backoff, 15)
            session.apply_settings.assert_not_called()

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
