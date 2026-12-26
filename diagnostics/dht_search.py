"""Cross-network BEP 44 smoke test. Never loads the user's library."""
import argparse
import asyncio
import hashlib
import tempfile
import time

from app.p2p.text_search import Search, lookup, snapshot
from app.p2p.torrent_client import TorrentClient


async def run(role, token, timeout, auto=False, allow_lsd=False):
    with tempfile.TemporaryDirectory() as work:
        await probe(role, token, timeout, work if auto else None, allow_lsd)


async def probe(role, token, timeout, directory, allow_lsd=False):
    client = TorrentClient(listen_port=0, dht_cache=None)
    client.start()
    client.search = search = Search(client._session, client.bootstrap, directory)
    discovery = asyncio.create_task(search.discovery.run(
        search, client.resolved_listen_interface)) if directory else None
    client._session.apply_settings({"enable_lsd": allow_lsd})
    start = time.monotonic()
    published = False
    task = None
    try:
        if role == "publish":
            rows = [dict(infohash=hashlib.sha1(f"{token}:{i}".encode()).hexdigest(),
                         title="Ёлочка в лесу" if i == 1 else f"Test {i}",
                         artist="Тест", album=token) for i in range(18)]
            root, items = snapshot(rows)
            print("root", root.hex(), "items", len(items))
            task = asyncio.create_task(search.publish(rows))
        elif not directory:
            root = bytes.fromhex(token)
            if len(root) != 20:
                raise ValueError("Expected a BEP 44 root hash")
        while time.monotonic() - start < timeout:
            print(round(time.monotonic() - start), "live", client.bootstrap.counts,
                  "libraries", len(search.roots()), search.state,
                  search.discovery.stats if discovery else {})
            if discovery and discovery.done():
                discovery.result()
                raise RuntimeError("Discovery stopped")
            if role == "publish":
                if search.state["status"] == "ready" and not published:
                    published = True
                    print("PUBLISHED", root.hex())
                    if not directory:
                        return
                if task.done():
                    task.result()
                    raise RuntimeError(search.state)
            else:
                try:
                    if directory:
                        if not search.roots():
                            await asyncio.sleep(5)
                            continue
                        hits, partial, _ = await search.find("тест елоч " + token)
                    else:
                        hits, partial = await asyncio.wait_for(lookup(root, "тест елоч", search.get), 30)
                    if hits and not partial:
                        if [rec["title"] for rec in hits] != ["Ёлочка в лесу"]:
                            raise ValueError("Unexpected search result")
                        print("FOUND", hits[0]["album"], hits[0]["title"], hits[0]["infohash"])
                        return
                except TimeoutError:
                    pass
            await asyncio.sleep(10 if task else 25)
        if role != "publish" or not search.state["root"]:
            raise TimeoutError("DHT search test did not complete")
    finally:
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if discovery:
            discovery.cancel()
            await asyncio.gather(discovery, return_exceptions=True)
        client.search = None
        client.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("role", choices=("publish", "read"))
    parser.add_argument("token", help="Unique synthetic album on publish, printed root ID on read")
    parser.add_argument("--timeout", type=int, default=420)
    parser.add_argument("--auto", action="store_true", help="Both sides use the same test album title")
    parser.add_argument("--allow-lsd", action="store_true", help="Allow local peer discovery for LAN tests")
    args = parser.parse_args()
    asyncio.run(run(args.role, args.token, args.timeout, args.auto, args.allow_lsd))
