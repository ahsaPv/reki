"""Run python -m diagnostics.dht_pair A TOKEN and ... B TOKEN in separate networks."""
import argparse
import asyncio
import hashlib
import ipaddress
import json
import re
import tempfile
import threading
import time
from pathlib import Path

import libtorrent as lt

from app.p2p.torrent_client import TorrentClient
from app.p2p.dht import snapshot


class Announcements:
    """Diagnostic only. Export the public DHT nodes chosen by libtorrent."""

    def __init__(self):
        self.nodes = {}
        self.own = set()
        self.lock = threading.Lock()

    def mark_request(self, ih):
        pass

    def on_alert(self, event):
        if isinstance(event, lt.external_ip_alert):
            with self.lock:
                self.own.add(str(event.external_address))
        if not isinstance(event, lt.dht_pkt_alert):
            return
        # Python bindings expose the destination only in the alert message.
        match = re.match(r"==> \[([\d.]+):(\d+)\].*'info_hash': '([0-9a-f]{40})'.*'announce_peer'", str(event))
        if match:
            host, port, ih = match.groups()
            ip = ipaddress.ip_address(host)
            if ip.is_global and not ip.is_multicast:
                with self.lock:
                    self.nodes.setdefault(ih, {})[(host, int(port))] = None

    def export(self, path, hashes):
        with self.lock:
            if not self.own:
                return
            result = {ih: [ep for ep in self.nodes.get(ih, {}) if ep[0] not in self.own][:8]
                      for ih in hashes}
        if all(result.values()):
            with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
                json.dump(result, f)
                tmp = Path(f.name)
            tmp.replace(path)


def metainfo(client, path, hints):
    ih, meta = client._build_torrent(str(path))
    nodes = []
    for host, port in hints[ih][:8]:
        ip = ipaddress.IPv4Address(host)
        if not ip.is_global or ip.is_multicast or not 1 <= int(port) <= 65535:
            raise ValueError("Invalid public DHT contact")
        nodes.append([str(ip).encode(), int(port)])
    if not nodes:
        raise ValueError("No bootstrap nodes")
    meta[b"nodes"] = nodes
    return ih, lt.torrent_info(meta)


async def run(root, role, token, bootstrap, cache=None, timeout=180, export=None, hints=None):
    client = TorrentClient(listen_port=0, dht_cache=cache)
    client.start()
    session = client._session
    try:
        session.apply_settings({"enable_lsd": False, "upload_rate_limit": 512 * 1024})
        if export:
            client._probe = trace = Announcements()
            session.apply_settings({"alert_mask": 0x7fffffff})
        contacts = set()
        if hints is not None:
            hints = json.loads(hints.read_text(encoding="utf-8"))
        for router in bootstrap:
            host, port = router.rsplit(":", 1)
            session.add_dht_node((host, int(port)))
        for side in "AB":
            path = root / (side + ".bin")
            path.write_bytes(hashlib.shake_256((token + side).encode()).digest(4194304))
            if hints is not None:
                ih, ti = metainfo(client, path, hints)
                contacts.update(ti.nodes())
                params = lt.add_torrent_params()
                params.ti = ti
                params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
                if side == role:
                    seed = ih
                    params.save_path = str(root)
                else:
                    target = ih
                    expected = hashlib.sha256(path.read_bytes()).digest()
                    path.unlink()
                    params.save_path = str(root / "empty")
                    record = {}
                client._handles[ih] = session.add_torrent(params)
            elif side == role:
                seed = client.seed(str(path))
            else:
                expected = hashlib.sha256(path.read_bytes()).digest()
                target, meta = client._build_torrent(str(path))
                path.unlink()
                hashes = lt.torrent_info(meta).info_hashes()
                record = {"v1": str(hashes.v1), "v2": str(hashes.v2)}
        print(lt.version, "port", client.session_port(), "seed", seed, "get", target)
        start = time.monotonic()
        task = asyncio.create_task(client.download(target, str(root / "empty"), record=record, timeout=timeout))
        first = None
        last = -10
        routes = {}
        announce = 0
        retry = 60
        while True:
            await asyncio.sleep(.2)
            elapsed = time.monotonic() - start
            if task.done() and first is None:
                first = task.result()
                print("first piece", round(elapsed, 2))
            handle = client._handles[target]
            state = handle.status()
            if elapsed - last >= 10:
                last = elapsed
                if export:
                    trace.export(export, (seed, target))
                routes = snapshot(session)
                print(round(elapsed), "routes4", len(routes.get(b"nodes", [])),
                      "routes6", len(routes.get(b"nodes6", [])), "live4/6", client.bootstrap.counts, "candidates",
                      state.list_peers, "connected", state.num_peers, "bytes", state.total_payload_download,
                      "sent", client._handles[seed].status().total_payload_upload)
                if contacts and not routes.get(b"nodes") and elapsed >= retry:
                    client.add_dht_nodes(contacts)
                    retry = elapsed + 90
            if elapsed >= announce and routes:
                announce = elapsed + 30
                for item in (target, seed):
                    client._handles[item].force_dht_announce()
            if first and state.is_seeding:
                if hashlib.sha256(first.read_bytes()).digest() != expected:
                    raise ValueError("SHA-256 mismatch")
                print("SHA-256 OK", round(elapsed, 2), "bytes", state.total_payload_download)
                break
            if elapsed > timeout + 30:
                raise TimeoutError("incomplete")
        # Keep seeding until the opposite direction has had time to finish.
        while client._handles[seed].status().total_payload_upload < 4194304:
            if time.monotonic() - start > timeout + 30:
                break
            await asyncio.sleep(1)
        await asyncio.sleep(3)
    finally:
        client.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["A", "B"])
    parser.add_argument("token", help="unique random string shared by both tests")
    parser.add_argument("--bootstrap", action="append", default=[], metavar="DNS:PORT")
    parser.add_argument("--cache", type=Path, help="Reuse only this node's DHT routing table")
    parser.add_argument("--timeout", type=int, default=180)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--export-nodes", type=Path)
    mode.add_argument("--use-nodes", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory), args.role, args.token, args.bootstrap, args.cache,
                        args.timeout, args.export_nodes, args.use_nodes))
