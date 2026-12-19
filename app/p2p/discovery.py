"""Reki directory rendezvous via BEP 5 and libtorrent's BEP 10 handshake."""
import asyncio
import hashlib
import ipaddress
import logging
import re
import time
from collections import OrderedDict

import libtorrent as lt

log = logging.getLogger(__name__)
# A protocol namespace, not the hash of a downloadable file.
SWARM = hashlib.sha1(b"reki:library-discovery:v1").digest()
AGENT = re.compile(rb"Reki/1\.0 \(library=([0-9a-f]{40})\)")
TTL = 1200
MAX_ROOTS = 64


class Discovery:
    def __init__(self, session, directory, *, loopback=False):
        self.session = session
        self.directory = str(directory)
        self.loopback = loopback
        self.handle = None
        self.own = None
        self.seen = OrderedDict()
        self.next_query = self.next_announce = 0
        self.dialed = set()

    def join(self, root=None):
        if self.handle is not None and root == self.own:
            return
        if self.handle is not None:
            self.session.remove_torrent(self.handle)
            self.handle = None
        # The Python binding has no custom extension hooks. 'v' is a Reki
        # convention, session-wide and visible to all peers of a public seed.
        if root:
            self.session.apply_settings({"user_agent": f"Reki/1.0 (library={root.hex()})"})
        self.own = root
        self.seen.pop(root, None)
        params = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + SWARM.hex())
        params.save_path = self.directory
        flags = lt.torrent_flags
        params.flags &= ~(flags.paused | flags.auto_managed)
        params.flags |= (flags.upload_mode | flags.default_dont_download | flags.disable_lsd
                         | flags.disable_dht | flags.disable_pex)
        params.max_connections = 32
        self.handle = self.session.add_torrent(params)
        self.next_query = self.next_announce = 0

    def peers(self, endpoints):
        # Only endpoints from a reply for our dedicated swarm may be dialed.
        if self.handle is None:
            return
        for host, port in endpoints:
            if len(self.dialed) >= 32:
                break
            ip = ipaddress.ip_address(host)
            if not (1024 <= port <= 65535) or ip in self.dialed:
                continue
            if self.loopback:
                if not ip.is_loopback:
                    continue
            elif not ip.is_global or ip.is_multicast or ip.is_reserved:
                continue
            self.dialed.add(ip)
            try:
                self.handle.connect_peer((host, port), lt.peer_info.dht)
            except RuntimeError:
                continue

    def observe(self, agent, now):
        if isinstance(agent, str):
            agent = agent.encode("utf-8")
        match = AGENT.fullmatch(agent) if isinstance(agent, bytes) else None
        if not match:
            return
        key = bytes.fromhex(match[1].decode("ascii"))
        if key == self.own or key == bytes(20):
            return
        self.seen[key] = now
        self.seen.move_to_end(key)
        if len(self.seen) > MAX_ROOTS:
            self.seen.popitem(last=False)

    def roots(self):
        cutoff = time.monotonic() - TTL
        while self.seen and next(iter(self.seen.values())) < cutoff:
            self.seen.popitem(last=False)
        return list(self.seen)

    def tick(self, root, ready):
        self.join(root)
        now = time.monotonic()
        for peer in self.handle.get_peer_info():
            self.observe(peer.client, now)
        if not ready:
            return
        if now >= self.next_query:
            self.next_query = now + (120 if self.roots() else 45)
            self.dialed.clear()
            self.session.dht_get_peers(lt.sha1_hash(SWARM))
        if now >= self.next_announce and self.session.listen_port():
            self.next_announce = now + (600 if self.roots() else 120)
            self.session.dht_announce(lt.sha1_hash(SWARM), self.session.listen_port())

    async def run(self, search):
        try:
            while True:
                try:
                    root = search.state.get("root")
                    ready = search.bootstrap is None or any(search.bootstrap.counts)
                    self.tick(bytes.fromhex(root) if root else None, ready)
                except RuntimeError:
                    log.warning("DHT directory discovery failed", exc_info=True)
                await asyncio.sleep(2)
        finally:
            if self.handle is not None:
                self.session.remove_torrent(self.handle)
                self.handle = None
