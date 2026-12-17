"""Outbound-only fallback for trusted Reki nodes behind NAT."""
import asyncio
import ipaddress
import json
import logging
import os
import re
import sys
from urllib.parse import urlsplit

log = logging.getLogger(__name__)


async def _bridge(ws, reader, writer, transferred=None):
    async def upload():
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                return
            await ws.send(chunk)

    async def download():
        received = 0
        async for chunk in ws:
            if not isinstance(chunk, bytes):
                return
            writer.write(chunk)
            await writer.drain()
            if transferred and received < 32768 <= received + len(chunk):
                transferred()
            received += len(chunk)

    tasks = [asyncio.create_task(upload()), asyncio.create_task(download())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        writer.close()


class Relay:
    def __init__(self, client, tracker_url):
        self.client = client
        self.punch = os.getenv("REKI_HOLEPUNCH", "0") == "1"
        self.forward = os.getenv("REKI_RELAY_DATA", "1") != "0"
        self.key = os.getenv("REKI_RELAY_KEY", "")
        self.url = ""
        self.tasks = set()
        self.downloads = {}
        self.bridges = {}
        self.punch_targets = {}
        if not self.key:
            if self.punch:
                raise ValueError("REKI_HOLEPUNCH requires REKI_RELAY_KEY")
            return
        url = urlsplit(tracker_url)
        if len(self.key) < 32 or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("Relay needs a key of at least 32 characters and a tracker URL")
        if url.scheme == "https":
            scheme = "wss"
        elif url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"):
            scheme = "ws"
        else:
            raise ValueError("REKI_RELAY_KEY requires an HTTPS tracker outside localhost")
        if self.punch:
            client.outgoing_utp = True
        self.url = f"{scheme}://{url.netloc}{url.path.rstrip('/')}/relay/"

    def _open(self, path):
        from websockets.asyncio.client import connect
        return connect(self.url + path, additional_headers={"Authorization": "Bearer " + self.key},
                       compression=None, max_size=65536, open_timeout=6, close_timeout=1)

    def _spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def start(self, hashes):
        if self.url and hashes:
            self._spawn(self._register(frozenset(hashes)))

    async def stop(self):
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _register(self, hashes):
        items = list(hashes)
        while True:
            try:
                port = self.client.session_port() if self.punch else 0
                async with self._open(f"source?utp={port}&data={int(self.forward)}") as ws:
                    for i in range(0, len(hashes), 1024):
                        await ws.send(json.dumps(items[i:i+1024]))
                    async for msg in ws:
                        req = json.loads(msg)
                        if (len(self.tasks) < 32 and req["ih"] in hashes
                                and re.fullmatch("[0-9a-f]{48}", req["ticket"])):
                            self._spawn(self._serve(req))
            except Exception as exc:
                log.warning("Relay registration failed: %s", type(exc).__name__)
            await asyncio.sleep(5)

    def _dial(self, ih, req):
        if not req.get("host"):
            return
        ip = ipaddress.ip_address(req["host"])
        port = int(req["port"])
        if ip.version == 4 and ip.is_global and not ip.is_multicast and 1024 <= port <= 65535:
            self.client.attach_peers_to(ih, [(str(ip), port)])
            if req.get("punch"):
                self.punch_targets[ih] = (str(ip), port)
                log.info("Coordinated uTP dial %s to %s:%d", ih, ip, port)

    async def _serve(self, req):
        try:
            self._dial(req["ih"], req)
            if not self.forward or not req.get("forward", True):
                return
            # Let direct and reverse connections win before forwarding bytes.
            await asyncio.sleep(3)
            async with self._open("join/" + req["ticket"]) as ws:
                host = self.client.resolved_listen_interface or "127.0.0.1"
                if self.client.session_port() != self.client.listen_port:
                    return
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, self.client.listen_port), 4)
                await _bridge(ws, reader, writer)
        except Exception as exc:
            log.debug("Relay source closed: %s", type(exc).__name__)

    def request(self, ih, handle, *, retry=False):
        # uTP may take several seconds to fall back to the local TCP
        # bridge. Never cancel an in-progress handshake on a retry tick.
        if retry and ih in self.bridges and ih in self.downloads:
            self.downloads.pop(ih).cancel()
        if self.url and re.fullmatch("[0-9a-f]{40}", ih) and (ih not in self.downloads or self.downloads[ih].done()):
            task = self._spawn(self._request(ih, handle, retry))
            self.downloads[ih] = task
            task.add_done_callback(lambda t: self.downloads.pop(ih, None)
                                   if self.downloads.get(ih) is t else None)

    async def _request(self, ih, handle, retry=False):
        try:
            if self.client.is_complete(ih):
                return
            port = self.client.session_port() if self.punch else self.client.listen_port
            path = f"get/{ih}/{port}?utp={int(self.punch)}&data={int(self.forward)}"
            async with self._open(path) as ws:
                msg = await asyncio.wait_for(ws.recv(), 14)
                if self.punch and msg != "ready":
                    self._dial(ih, json.loads(msg))
                    if not self.forward:
                        return
                    msg = await asyncio.wait_for(ws.recv(), 14)
                if not self.forward or msg != "ready" or self.client.is_complete(ih) or (not retry and handle.status().num_peers):
                    return
                outgoing = self.client.resolved_outgoing_interface or "127.0.0.1"
                # Linux can bind an outgoing socket to the uplink IP even
                # when the TCP destination is on loopback.
                host = "127.0.0.1" if sys.platform.startswith("linux") else outgoing
                result = asyncio.get_running_loop().create_future()

                def accept(reader, writer):
                    if result.done() or writer.get_extra_info("peername")[0] not in (host, outgoing):
                        writer.close()
                    else:
                        result.set_result((reader, writer))

                async with await asyncio.start_server(accept, host, 0) as listener:
                    port = listener.sockets[0].getsockname()[1]
                    # This local listener is TCP only. Do not advertise uTP
                    # support for it, even when punching is enabled globally.
                    handle.connect_peer((host, port), 0, 0)
                    try:
                        reader, writer = await asyncio.wait_for(result, 8)
                    except asyncio.TimeoutError:
                        status = handle.status()
                        log.warning("Local bridge timeout: paused=%s peers=%d candidates=%d",
                                    status.paused, status.num_peers, status.connect_candidates)
                        raise
                log.info("BitTorrent relay connected for %s", ih)
                self.bridges[ih] = (host, port)
                try:
                    def record_transfer():
                        self.client.last_routes[ih] = "Relay"
                    await _bridge(ws, reader, writer, record_transfer)
                finally:
                    if self.bridges.get(ih) == (host, port):
                        self.bridges.pop(ih, None)
        except Exception as exc:
            log.warning("Relay unavailable for %s: %s", ih, type(exc).__name__)
