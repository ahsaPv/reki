"""Persist only public DHT routing contacts, never torrent peer lists."""
import ipaddress
import logging
import os
from pathlib import Path
import tempfile
import time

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
        self.next_check = time.monotonic() + 30
        self.backoff = 30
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
        self.next_check = now + 300
        try:
            state = snapshot(session)
            self.counts = (len(state.get(b"nodes", [])), len(state.get(b"nodes6", [])))
            if self.counts[0] >= 8:
                self.backoff = 30
            elif not closing:
                for router in ROUTERS:
                    session.add_dht_node(router)
                self.backoff = min(300, self.backoff * 2)
                self.next_check = now + self.backoff
            self.save(state)
        except Exception:
            log.exception("DHT maintenance failed")
