import asyncio
import os
import secrets
import socket
import unittest
from unittest.mock import Mock, patch

import uvicorn
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus

import tracker
from app.p2p.relay import Relay
from app.p2p.torrent_client import TorrentClient


class RelayTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_opt_in_and_tls(self):
        with patch.dict(os.environ, REKI_RELAY_KEY=""):
            self.assertFalse(Relay(Mock(), "http://example.org").url)
        with patch.dict(os.environ, REKI_RELAY_KEY=secrets.token_hex(32), REKI_HOLEPUNCH="1"):
            with self.assertRaises(ValueError):
                Relay(Mock(), "http://example.org")
            self.assertEqual(Relay(Mock(), "https://example.org").url, "wss://example.org/relay/")

    def test_native_mode_without_key(self):
        client = TorrentClient(outgoing_utp=False)
        with patch.dict(os.environ, REKI_RELAY_KEY="", REKI_HOLEPUNCH="1"):
            relay = Relay(client, "http://example.org")
        self.assertTrue(client.outgoing_utp)
        self.assertFalse(relay.url)

    async def test_tracker_has_no_byte_bridge(self):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = "http://127.0.0.1:%s" % sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(tracker.app, log_level="error", lifespan="off"))
        with patch.dict(os.environ, REKI_RELAY_KEY=secrets.token_hex(32)):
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
                self.assertFalse(any("join/" in r.path for r in tracker.relay_router.routes))
                with self.assertRaises(InvalidStatus):
                    async with connect(url.replace("http:", "ws:") + "/relay/join/" + "a"*48,
                                       additional_headers={"Authorization": "Bearer " + os.environ["REKI_RELAY_KEY"]}):
                        self.fail("unexpected data channel")
            finally:
                server.should_exit = True
                await asyncio.wait_for(task, 6)
                sock.close()
