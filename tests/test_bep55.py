"""BEP 55 wire interoperability, with discovery disabled and no Reki server."""
import asyncio
import os
import socket
import struct
import tempfile
import unittest
from unittest.mock import patch
from contextlib import ExitStack
from pathlib import Path

import libtorrent as lt

from app.p2p.torrent_client import TorrentClient
from app.p2p.ports import automatic_port


async def extension(reader, number):
    while True:
        size, = struct.unpack("!I", await reader.readexactly(4))
        frame = await reader.readexactly(size)
        if frame[:2] == bytes((20, number)):
            return frame[2:]


def send_extension(writer, number, payload):
    writer.write(struct.pack("!IBB", len(payload)+2, 20, number) + payload)


def address(port):
    return b"\x00" + socket.inet_aton("127.0.0.1") + struct.pack("!H", port)


class NativePunchTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.file = self.root / "sample.wav"
        self.file.write_bytes(os.urandom(512000))

    def node(self):
        client = TorrentClient(outgoing_interface="127.0.0.1")
        client._session = lt.session(dict(
            listen_interfaces=f"127.0.0.1:{automatic_port('127.0.0.1')}", enable_upnp=False, enable_natpmp=False,
            enable_dht=False, enable_lsd=False, enable_outgoing_utp=True,
            enable_incoming_utp=True, allow_multiple_connections_per_ip=True,
            close_redundant_connections=False, upload_rate_limit=256000))
        self.addCleanup(client.stop)
        return client

    async def handshake(self, node, v1):
        # A standard extension handshake from a test peer in the same swarm.
        reader, writer = await asyncio.open_connection("127.0.0.1", node.session_port())
        self.addCleanup(writer.close)
        writer.write(b"\x13BitTorrent protocol" + bytes.fromhex("0000000000100000")
                     + bytes.fromhex(v1) + os.urandom(20))
        reply = await asyncio.wait_for(reader.readexactly(68), 4)
        self.assertEqual(reply[28:48], bytes.fromhex(v1))
        send_extension(writer, 0, lt.bencode({b"m": {b"ut_holepunch": 77}}))
        msg = lt.bdecode(await asyncio.wait_for(extension(reader, 0), 4))
        self.assertIn(b"ut_holepunch", msg[b"m"])
        return reader, writer, msg[b"m"][b"ut_holepunch"]

    async def test_native_introducer(self):
        middle = self.node()
        ih = middle.seed(str(self.file))
        v1 = middle.hashes_for(ih)["v1"]
        r1, w1, tag = await self.handshake(middle, v1)
        r2, w2, _ = await self.handshake(middle, v1)
        a, b = [address(w.get_extra_info("sockname")[1]) for w in (w1, w2)]
        await asyncio.sleep(.1)
        send_extension(w1, tag, b"\x00" + b + bytes(4))
        for reader, target in [(r1, b), (r2, a)]:
            data = await asyncio.wait_for(extension(reader, 77), 4)
            self.assertEqual(data[:8], b"\x01" + target)

    async def test_dht_restart_preserves_active_transfer(self):
        seed, player = self.node(), self.node()
        player._session.apply_settings({"dht_bootstrap_nodes": "", "enable_dht": True})
        original = os.urandom(3 * 1024 * 1024)
        self.file.write_bytes(original)
        ih = seed.seed(str(self.file))
        seed._handles[ih].set_upload_limit(512 * 1024)
        path = await player.download(
            ih, str(self.root / "download"), timeout=12, record=seed.hashes_for(ih),
            peers=[("127.0.0.1", seed.session_port())])
        handle = player._handles[ih]
        self.assertFalse(player.is_complete(ih))
        port = player.session_port()
        cache = player.routing
        cache.next_retry = cache.next_check = cache.next_restart = 0
        with patch("app.p2p.dht.ROUTERS", ()):
            cache.maintain(player._session)
        self.assertEqual(cache.restarts, 1)
        self.assertTrue(await player.wait_for_range(ih, 0, None, timeout=15))
        self.assertEqual(player.session_port(), port)
        self.assertTrue(handle.is_valid())
        self.assertTrue(player._session.is_dht_running())
        self.assertEqual(path.read_bytes(), original)

    async def test_seed_loss_mid_download(self):
        # Isolate scheduling from discovery. Both local peers are submitted
        # once, before the failure. Reki must not have to redial either one.
        original = os.urandom(4 * 1024 * 1024)
        self.file.write_bytes(original)
        seeds = [self.node(), self.node()]
        player = self.node()
        for node in seeds:
            ih = node.seed(str(self.file))
            node._handles[ih].set_upload_limit(512 * 1024)
        path = await player.download(
            ih, str(self.root / "download"), timeout=12, record=seeds[0].hashes_for(ih),
            peers=[("127.0.0.1", node.session_port()) for node in seeds])
        self.assertFalse(player.is_complete(ih))
        active = max(seeds, key=lambda node: node._handles[ih].status().total_payload_upload)
        self.assertGreater(active._handles[ih].status().total_payload_upload, 0)
        active.stop()
        self.assertTrue(await player.wait_for_range(ih, len(original) - 65536, None, timeout=12))
        self.assertTrue(await player.wait_for_range(ih, 0, None, timeout=15))
        self.assertEqual(path.read_bytes(), original)

    async def test_connect_transfers_without_forwarding(self):
        seed, player = self.node(), self.node()
        ih = seed.seed(str(self.file))
        hashes = seed.hashes_for(ih)
        task = asyncio.create_task(player.download(ih, str(self.root / "download"),
                                                   record=hashes, timeout=12))
        self.addCleanup(task.cancel)
        for _ in range(60):
            if ih in player._handles and not player._handles[ih].status().paused:
                break
            await asyncio.sleep(.05)
        self.assertEqual(player.hashes_for(ih)["v1"], hashes["v1"])
        # Only the test introducer speaks TCP. Both actual peers receive
        # ut_holepunch connect messages; neither calls connect_peer manually.
        links = [await self.handshake(node, hashes["v1"]) for node in (seed, player)]
        for (_, writer, tag), other in zip(links, (player, seed)):
            send_extension(writer, tag, b"\x01" + address(other.session_port()) + bytes(4))
        path = await task
        self.assertTrue(await player.wait_for_range(ih, 0, None, timeout=8))
        self.assertEqual(path.read_bytes(), self.file.read_bytes())
        self.assertTrue(any(p.flags & lt.peer_info.holepunched for node in (seed, player)
                            for p in node._handles[ih].get_peer_info()))
