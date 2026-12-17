import asyncio
import os
import secrets
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import libtorrent as lt
import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

import tracker
from app.p2p import relay_tracker
from app.p2p.relay import Relay
from app.p2p.torrent_client import TorrentClient


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_opt_in_and_tls(self):
        with patch.dict(os.environ, REKI_RELAY_KEY=""):
            self.assertFalse(Relay(None, "http://example.org").url)
        with patch.dict(os.environ, REKI_RELAY_KEY=secrets.token_hex(32)):
            with self.assertRaises(ValueError):
                Relay(None, "http://example.org")
            self.assertEqual(Relay(None, "https://example.org").url, "wss://example.org/relay/")

    async def test_reverse_dial(self):
        client = Mock()
        relay = Relay(client, "http://127.0.0.1")
        for host in ("127.0.0.1", "192.168.1.1", "8.8.8.8"):
            with patch("app.p2p.relay.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)):
                with self.assertRaises(asyncio.CancelledError):
                    await relay._serve(dict(host=host, port=6881, ih="a" * 40))
        client.attach_peers_to.assert_called_once_with("a" * 40, [("8.8.8.8", 6881)])

    async def test_two_isolated_torrent_sessions(self):
        # No discovery, no third-party announce, no direct peer endpoints.
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:%s" % sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(tracker.app, log_level="error", lifespan="off"))
        clients = []
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, REKI_RELAY_KEY=secrets.token_hex(32)):
            task = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                for _ in range(100):
                    if server.started:
                        break
                    await asyncio.sleep(.02)
                self.assertTrue(server.started)
                with self.assertRaises(InvalidStatus) as denied:
                    async with connect(url.replace("http:", "ws:") + "/relay/source"):
                        self.fail("unauthenticated relay access")
                self.assertEqual(denied.exception.response.status_code, 403)
                for _ in range(2):
                    client = TorrentClient(outgoing_interface="127.0.0.1")
                    client._session = lt.session(dict(
                        listen_interfaces="127.0.0.1:0", enable_upnp=False,
                        enable_natpmp=False, enable_dht=False, enable_lsd=False,
                        enable_outgoing_utp=False))
                    client._listen_port = client.session_port()
                    client.relay = Relay(client, url)
                    clients.append(client)
                seed, player = clients
                original = Path(tmp) / "sample.wav"
                original.write_bytes(os.urandom(320000))
                ih = seed.seed(str(original))
                seed.relay.start({ih})
                for _ in range(100):
                    if ih in relay_tracker._sources:
                        break
                    await asyncio.sleep(.02)
                self.assertIn(ih, relay_tracker._sources)
                result = await player.download(ih, str(Path(tmp) / "cache"), timeout=12)
                self.assertTrue(await player.wait_for_range(ih, 0, None, timeout=5))
                self.assertEqual(Path(result).read_bytes(), original.read_bytes())
            finally:
                for client in clients:
                    await client.relay.stop()
                    client.stop()
                server.should_exit = True
                await asyncio.wait_for(task, 6)
                sock.close()
            self.assertFalse(relay_tracker._pending)
            self.assertFalse(relay_tracker._sources)
