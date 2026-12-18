"""Run python -m diagnostics.dht_pair A TOKEN and ... B TOKEN in separate networks."""
import argparse
import asyncio
import hashlib
import tempfile
import time
from pathlib import Path

import libtorrent as lt

from app.p2p.torrent_client import TorrentClient


async def run(root, role, token, bootstrap):
    client = TorrentClient(listen_port=0, listen_on_uplink=False)
    client.start()
    session = client._session
    try:
        session.apply_settings({"enable_lsd": False, "upload_rate_limit": 512 * 1024})
        for router in bootstrap:
            host, port = router.rsplit(":", 1)
            session.add_dht_node((host, int(port)))
        for side in "AB":
            path = root / (side + ".bin")
            path.write_bytes(hashlib.shake_256((token + side).encode()).digest(4194304))
            if side == role:
                seed = client.seed(str(path))
            else:
                expected = hashlib.sha256(path.read_bytes()).digest()
                target, meta = client._build_torrent(str(path))
                path.unlink()
                hashes = lt.torrent_info(meta).info_hashes()
                record = {"v1": str(hashes.v1), "v2": str(hashes.v2)}
        print(lt.version, "port", client.session_port(), "seed", seed, "get", target)
        start = time.monotonic()
        task = asyncio.create_task(client.download(target, str(root / "empty"), record=record, timeout=180))
        first = None
        last = -10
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
                print(round(elapsed), "dht", session.status().dht_nodes, "candidates",
                      state.list_peers, "connected", state.num_peers, "bytes", state.total_payload_download)
                for item in (target, seed):
                    client._handles[item].force_dht_announce()
            if first and state.is_seeding:
                if hashlib.sha256(first.read_bytes()).digest() != expected:
                    raise ValueError("SHA-256 mismatch")
                print("SHA-256 OK", round(elapsed, 2), "bytes", state.total_payload_download)
                break
            if elapsed > 210:
                raise TimeoutError("incomplete")
        # Keep seeding until the opposite direction has had time to finish.
        await asyncio.sleep(45)
    finally:
        client.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=["A", "B"])
    parser.add_argument("token", help="unique random string shared by both tests")
    parser.add_argument("--bootstrap", action="append", default=[], metavar="DNS:PORT")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        asyncio.run(run(Path(directory), args.role, args.token, args.bootstrap))
