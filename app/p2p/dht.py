"""Public DHT routing contacts and trackerless BEP 5 metadata."""
from collections import deque
import ipaddress
import logging
import os
from pathlib import Path
import tempfile
import time
import warnings

import libtorrent as lt

log = logging.getLogger(__name__)
ROUTERS = (
    ("dht.libtorrent.org", 25401), ("dht.transmissionbt.com", 6881),
    ("router.bt.ouinet.work", 6881),
)
DHT_PACKET = int(lt.alert.category_t.dht_log_notification)


def contacts(state):
    result = {}
    if not isinstance(state, dict):
        return result
    # libtorrent 2.1 can serialize both address families under "nodes".
    values = [raw for name in (b"nodes", b"nodes6")
              if isinstance(state.get(name), list) for raw in state[name]]
    for key, size in ((b"nodes", 6), (b"nodes6", 18)):
        valid = []
        for raw in values:
            if not isinstance(raw, bytes) or len(raw) != size or raw[-2:] == bytes(2):
                continue
            host = ipaddress.ip_address(raw[:-2])
            if host.is_global and not host.is_multicast and not host.is_reserved and raw not in valid:
                valid.append(raw)
            if len(valid) >= 128:
                break
        if valid:
            result[key] = valid
    return result


def snapshot(session):
    return contacts(lt.write_session_params(session.session_state()).get(b"dht state"))


class Bootstrap:
    """Use public BEP 5 referrals received during native DHT traversal."""

    def __init__(self):
        self.pending = deque(maxlen=128)
        self.recent = deque(maxlen=256)
        self.next_batch = 0
        self.external = set()
        self.live = {}
        self.counts = (0, 0)
        self.next_live = 0
        self.collecting = False
        self.started = time.monotonic()
        self.queries = deque(maxlen=256)

    def _count(self):
        hosts = {host for table in self.live.values() for _, host, _ in table}
        v6 = sum(":" in host for host in hosts)
        self.counts = (len(hosts) - v6, v6)

    def receive(self, event):
        if isinstance(event, lt.external_ip_alert):
            self.external = self.external | {str(event.external_address)}
        if isinstance(event, lt.dht_live_nodes_alert):
            self.update_live(str(event.node_id), event.nodes)
        if not self.collecting or not isinstance(event, lt.dht_pkt_alert):
            return
        try:
            packet = event.pkt_buf
            message = lt.bdecode(packet() if callable(packet) else packet)
            tx = message.get(b"t")
            if not isinstance(tx, bytes) or not 1 <= len(tx) <= 8:
                return
            # The Python binding only exposes direction and remote endpoint
            # in the alert's prefix. Ignore packets with an unknown format.
            prefix = str(event).partition(" {")[0]
            if prefix[4:6] != "[[" or len(prefix) > 80:
                return
            key = (prefix[4:], tx)
            if message.get(b"y") == b"q" and message.get(b"q") in (b"find_node", b"get_peers"):
                if prefix.startswith("==> "):
                    self.queries.append((key, time.monotonic()))
                return
            if message.get(b"y") != b"r" or not prefix.startswith("<== "):
                return
            now = time.monotonic()
            while self.queries and now - self.queries[0][1] > 15:
                self.queries.popleft()
            entry = next((item for item in self.queries if item[0] == key), None)
            if entry is None:
                return
            self.queries.remove(entry)
            self.learn(message[b"r"].get(b"nodes", b""))
        except (ValueError, KeyError, TypeError, RuntimeError, AttributeError):
            return

    def update_live(self, local_id, nodes):
        table = []
        for node in nodes:
            host, port = node["endpoint"]
            ip = ipaddress.ip_address(host)
            if ip.is_global and not ip.is_multicast and not ip.is_reserved and port:
                table.append((int(str(node["nid"]), 16), host, port))
        self.live = {**self.live, local_id: table}
        self._count()

    def closest(self, infohash):
        """BEP 5: select routing nodes by XOR distance, never torrent peers."""
        target = int(infohash, 16)
        candidates = sorted((nid ^ target, host, port) for table in self.live.values()
                            for nid, host, port in table if host not in self.external)
        return [[host.encode(), port] for _, host, port in candidates[:8]]

    def learn(self, nodes):
        if not isinstance(nodes, bytes) or len(nodes) % 26:
            return
        for i in range(0, min(len(nodes), 26 * 16), 26):
            ip = ipaddress.IPv4Address(nodes[i+20:i+24])
            port = int.from_bytes(nodes[i+24:i+26], "big")
            if not ip.is_global or ip.is_multicast or ip.is_reserved or not port or str(ip) in self.external:
                continue
            if ip not in self.recent:
                self.recent.append(ip)
                self.pending.append((str(ip), port))

    def advance(self, session, counts, diagnostic=False):
        now = time.monotonic()
        if now >= self.next_live:
            self.next_live = now + (30 if counts[0] >= 32 else 10)
            state = lt.write_session_params(session.session_state()).get(b"dht state", {})
            ids = [raw[:20] for raw in state.get(b"node-id", []) if len(raw) >= 20]
            current = {i.hex() for i in ids}
            self.live = {k: v for k, v in self.live.items() if k in current}
            self._count()
            for node_id in ids:
                session.dht_live_nodes(lt.sha1_hash(node_id))
        # Avoid per-packet alerts on established or IPv4-only sessions.
        collecting = self.counts[0] < 16 and (counts[1] > 0 or self.counts[1] > 0
                                               or (self.collecting and now - self.started < 15))
        if collecting != self.collecting and not diagnostic:
            mask = session.get_settings()["alert_mask"]
            session.apply_settings({"alert_mask": mask | DHT_PACKET if collecting else mask & ~DHT_PACKET})
        self.collecting = collecting
        if not collecting:
            self.pending.clear()
            self.queries.clear()
            return
        if now < self.next_batch or not self.pending:
            return
        self.next_batch = now + 2
        for _ in range(min(4, len(self.pending))):
            session.add_dht_node(self.pending.popleft())


class RoutingCache:
    def __init__(self, path):
        self.path = Path(path) if path else None
        self.reset()

    def reset(self):
        now = time.monotonic()
        self.next_check = self.next_retry = now + 10
        self.next_restart = now + 60
        self.next_save = now + 30
        self.backoff = 15
        self.restarts = self.retries = 0
        self._cursor = 0
        self.counts = (0, 0)

    def load(self):
        if not self.path:
            return {}
        try:
            stat = self.path.stat()
            if stat.st_size <= 16384 and time.time() - stat.st_mtime < 7 * 86400:
                return contacts(lt.bdecode(self.path.read_bytes()))
        except FileNotFoundError:
            pass
        except (OSError, RuntimeError, ValueError):
            log.warning("Ignoring invalid DHT cache %s", self.path)
        return {}

    def save(self, state):
        if not self.path or not state:
            return
        # A partial startup snapshot must not evict the last usable table.
        # Leave its timestamp intact so stale contacts still expire.
        if len(state.get(b"nodes", [])) < 8:
            previous = self.load()
            if len(previous.get(b"nodes", [])) >= 8:
                return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False)
        tmp = Path(out.name)
        try:
            with out:
                out.write(lt.bencode(state))
            os.replace(tmp, self.path)
        finally:
            tmp.unlink(missing_ok=True)

    def maintain(self, session, closing=False, live4=None):
        now = time.monotonic()
        if not closing and now < self.next_check:
            return
        self.next_check = now + 10
        try:
            state = snapshot(session)
            self.counts = (len(state.get(b"nodes", [])), len(state.get(b"nodes6", [])))
            if not closing:
                self._recover(session, now, live4)
            if closing or now >= self.next_save:
                self.next_save = now + 120
                self.save(state)
        except Exception:
            log.exception("DHT maintenance failed")

    def _recover(self, session, now, live4=None):
        if (self.counts[0] if live4 is None else live4) >= 8:
            self.backoff = 15
            self.next_retry = now + 10
            self.next_restart = now + 60
            return
        if now < self.next_retry:
            return
        self.next_retry = now + self.backoff
        self.backoff = min(60, self.backoff * 2)
        if session.get_settings().get("enable_dht") is False:
            return
        if not any(self.counts) and now >= self.next_restart:
            # The cache excludes non-public addresses. Don't tear down a
            # working private or IPv6 DHT just because its export is empty.
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)
                live = session.status().dht_nodes
            if live == 0:
                self.next_restart = now + 180
                session.apply_settings({"enable_dht": False})
                session.apply_settings({"enable_dht": True})
                self.restarts += 1
                log.info("Restarted empty DHT inside the existing BitTorrent session")
        # Reuse known contacts even if DNS is temporarily unavailable.
        for values in self.load().values():
            offset = self._cursor % len(values)
            for raw in (values[offset:] + values[:offset])[:8]:
                session.add_dht_node((str(ipaddress.ip_address(raw[:-2])),
                                      int.from_bytes(raw[-2:], "big")))
        self._cursor += 8
        for router in ROUTERS:
            session.add_dht_node(router)
        self.retries += 1
