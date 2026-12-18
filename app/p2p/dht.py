"""Persist only public DHT routing contacts, never torrent peer lists."""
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


def contacts(state):
    result = {}
    if not isinstance(state, dict):
        return result
    for key, size in ((b"nodes", 6), (b"nodes6", 18)):
        values = state.get(key, [])
        if not isinstance(values, list):
            continue
        valid = []
        for raw in values:
            if not isinstance(raw, bytes) or len(raw) != size or raw[-2:] == bytes(2):
                continue
            host = ipaddress.ip_address(raw[:-2])
            if host.is_global and not host.is_multicast and raw not in valid:
                valid.append(raw)
            if len(valid) >= 128:
                break
        if valid:
            result[key] = valid
    return result


def snapshot(session):
    return contacts(lt.write_session_params(session.session_state()).get(b"dht state"))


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

    def maintain(self, session, closing=False):
        now = time.monotonic()
        if not closing and now < self.next_check:
            return
        self.next_check = now + 10
        try:
            state = snapshot(session)
            self.counts = (len(state.get(b"nodes", [])), len(state.get(b"nodes6", [])))
            if not closing:
                self._recover(session, now)
            if closing or now >= self.next_save:
                self.next_save = now + 120
                self.save(state)
        except Exception:
            log.exception("DHT maintenance failed")

    def _recover(self, session, now):
        if self.counts[0] >= 8:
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
