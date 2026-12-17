"""Optional address exchange with older Reki nodes. No audio transport."""
import asyncio
import ipaddress
import json
import logging
import os
import re
from urllib.parse import urlsplit

log = logging.getLogger(__name__)


class Relay:
    def __init__(self, client, tracker_url):
        self.client = client
        self.punch = os.getenv("REKI_HOLEPUNCH", "0") == "1"
        self.key = os.getenv("REKI_RELAY_KEY", "")
        self.url = ""
        self.tasks = set()
        self.downloads = {}
        if self.punch:
            client.outgoing_utp = True
        # Native BEP 55 does not depend on WebSockets or a shared secret.
        if not self.key or not self.punch:
            return
        url = urlsplit(tracker_url)
        if len(self.key) < 32 or not url.hostname or url.username or url.query or url.fragment:
            raise ValueError("Rendezvous needs a key of at least 32 characters and a tracker URL")
        if url.scheme == "https":
            scheme = "wss"
        elif url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1"):
            scheme = "ws"
        else:
            raise ValueError("REKI_RELAY_KEY requires an HTTPS tracker outside localhost")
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
                port = self.client.session_port()
                async with self._open(f"source?utp={port}&data=0") as ws:
                    for i in range(0, len(hashes), 1024):
                        await ws.send(json.dumps(items[i:i+1024]))
                    async for msg in ws:
                        req = json.loads(msg)
                        if req.get("ih") in hashes:
                            self._dial(req["ih"], req)
            except Exception as exc:
                log.warning("Rendezvous registration failed: %s", type(exc).__name__)
            await asyncio.sleep(5)

    def _dial(self, ih, req):
        if not req.get("host"):
            return
        ip = ipaddress.ip_address(req["host"])
        port = int(req["port"])
        if ip.version == 4 and ip.is_global and not ip.is_multicast and 1024 <= port <= 65535:
            self.client.attach_peers_to(ih, [(str(ip), port)])
            if req.get("punch"):
                log.info("Coordinated uTP dial %s to %s:%d", ih, ip, port)

    def request(self, ih):
        if not self.url or not re.fullmatch("[0-9a-f]{40}", ih) or ih in self.downloads:
            return
        task = self._spawn(self._request(ih))
        self.downloads[ih] = task
        task.add_done_callback(lambda _: self.downloads.pop(ih, None))

    async def _request(self, ih):
        if self.client.is_complete(ih):
            return
        port = self.client.session_port()
        try:
            async with self._open(f"get/{ih}/{port}?utp=1&data=0") as ws:
                message = await asyncio.wait_for(ws.recv(), 5)
                if isinstance(message, str):
                    self._dial(ih, json.loads(message))
        except Exception as exc:
            log.debug("No rendezvous for %s: %s", ih, type(exc).__name__)
