"""Content-addressed, trackerless text search over libtorrent BEP 44 items."""
import asyncio
import hashlib
import logging
import re
import unicodedata
from collections import OrderedDict

import libtorrent as lt

from .discovery import Discovery, SWARM

log = logging.getLogger(__name__)
# 4 bytes left for the bencoded byte-string length and colon.
MAX_ITEM = 996
BITS = 768
FANOUT = 8
DEPTH = 3
LEAF = b"rk1L"
BRANCH = b"rk1B"


def words(value):
    text = unicodedata.normalize("NFKC", value).casefold().replace("ё", "е")
    return re.findall(r"[^\W_]+", text)


def mask(tokens):
    """Two Bloom filter bits per trigram. Always verify hits against text."""
    result = 0
    for token in tokens:
        for i in range(len(token) - 2):
            h = hashlib.blake2s(token[i:i+3].encode(), digest_size=4).digest()
            for pair in (h[:2], h[2:]):
                result |= 1 << (int.from_bytes(pair, "big") % BITS)
    return result


def target(data):
    return hashlib.sha1(lt.bencode(data)).digest()


def pack(record):
    hashes = [bytes.fromhex(record.get(k) or "") for k in ("infohash", "v1", "v2")]
    tags = [(record.get(k) or "").encode()[:220].decode(errors="ignore").encode()
            for k in ("artist", "title", "album")]
    return hashes + tags + [int(record.get("duration") or 0), int(record.get("size") or 0)]


def unpack(row):
    if not isinstance(row, list) or len(row) != 8:
        raise ValueError("Invalid search record")
    ih, v1, v2, artist, title, album, duration, size = row
    if (not all(isinstance(v, bytes) for v in row[:6]) or len(ih) != 20
            or len(v1) not in (0, 20) or len(v2) not in (0, 32)
            or ((v1 or v2) and ih not in (v1, v2[:20]))
            or not isinstance(duration, int) or not 0 <= duration <= 2**31
            or not isinstance(size, int) or not 0 <= size <= 2**50):
        raise ValueError("Invalid search metadata")
    tags = [s.decode() for s in (artist, title, album)]
    if any(len(s) > 220 for s in row[3:6]) or any("\x00" in s for s in tags):
        raise ValueError("Invalid tag")
    return dict(infohash=ih.hex(), v1=v1.hex(), v2=v2.hex(), artist=tags[0],
                title=tags[1], album=tags[2], duration=duration, size=size)


def terms(record):
    return words(" ".join(record[k] for k in ("artist", "title", "album")))


def snapshot(records):
    """Return children before parents. No file paths, peer endpoints or audio."""
    items = {}
    level = []

    def store(data, bits):
        if len(data) > MAX_ITEM:
            raise ValueError("Oversized BEP 44 item")
        key = target(data)
        items[key] = data
        return key, bits

    rows, bits = [], 0
    unique = {r["infohash"]: r for r in records}
    for record in sorted(unique.values(), key=lambda r: (r.get("artist", ""), r["infohash"])):
        row = pack(record)
        if rows and len(LEAF + lt.bencode(rows + [row])) > MAX_ITEM:
            level.append(store(LEAF + lt.bencode(rows), bits))
            rows, bits = [], 0
        rows.append(row)
        bits |= mask(terms(unpack(row)))
    if not rows:
        raise ValueError("Empty catalog")
    level.append(store(LEAF + lt.bencode(rows), bits))
    if len(level) > FANOUT ** DEPTH:
        raise ValueError("Catalog exceeds 512 search pages")
    while len(level) > 1:
        parents = []
        for offset in range(0, len(level), FANOUT):
            branch, bits = bytearray(BRANCH), 0
            for key, child_bits in level[offset:offset+FANOUT]:
                branch.extend(key + child_bits.to_bytes(BITS // 8, "big"))
                bits |= child_bits
            parents.append(store(bytes(branch), bits))
        level = parents
    return level[0][0], items


async def lookup(root, query, get, limit=150):
    tokens = words(query)
    wanted = mask(tokens)
    if not wanted:
        raise ValueError("Нужно хотя бы одно слово из трёх символов")
    pending = [(root, 0)]
    visited, found = set(), {}
    partial = False
    while pending and len(visited) < 96 and len(found) < limit:
        batch = []
        while pending and len(batch) < 4 and len(visited) < 96:
            key, depth = pending.pop()
            if key not in visited:
                visited.add(key)
                batch.append((key, depth))
        pages = await asyncio.gather(*(get(k) for k, _ in batch))
        for (key, depth), data in zip(batch, pages):
            if data is None:
                partial = True
                continue
            if len(data) > MAX_ITEM or target(data) != key:
                raise ValueError("Неверный хеш страницы DHT")
            if data.startswith(BRANCH):
                stride = 20 + BITS // 8
                if (depth >= DEPTH or not 0 < len(data)-4 <= FANOUT*stride
                        or (len(data)-4) % stride):
                    raise ValueError("Некорректная ветка DHT")
                for i in range(4, len(data), stride):
                    bits = int.from_bytes(data[i+20:i+stride], "big")
                    if bits & wanted == wanted:
                        pending.append((data[i:i+20], depth+1))
            elif data.startswith(LEAF):
                try:
                    rows = lt.bdecode(data[4:])
                except RuntimeError as exc:
                    raise ValueError("Invalid search page") from exc
                if not isinstance(rows, list) or not rows:
                    raise ValueError("Invalid search page")
                for row in rows:
                    record = unpack(row)
                    text = terms(record)
                    if all(any(t in word for word in text) for t in tokens):
                        found[record["infohash"]] = record
            else:
                raise ValueError("Неизвестный формат индекса")
    return list(found.values())[:limit], partial or bool(pending) or len(found) > limit


class Search:
    """One event loop owns the pending operations, libtorrent alerts arrive on its pump."""
    def __init__(self, session, bootstrap=None, directory=None):
        self.loop = asyncio.get_running_loop()
        self.session = session
        self.bootstrap = bootstrap
        self.pending = {}
        self.cache = OrderedDict()
        self.busy = asyncio.Lock()
        self.state = {"status": "read", "root": None}
        self.discovery = Discovery(session, directory) if directory is not None else None
        self.cursor = 0

    def roots(self):
        return self.discovery.roots() if self.discovery else []

    def alert(self, event):
        if isinstance(event, lt.dht_get_peers_reply_alert):
            if self.discovery and str(event.info_hash) == SWARM.hex():
                peers = event.peers
                endpoints = list(peers() if callable(peers) else peers)[:64]
                self.loop.call_soon_threadsafe(self.discovery.peers, endpoints)
            return
        if isinstance(event, lt.dht_immutable_item_alert):
            try:
                value = event.item
            except (ValueError, TypeError, RuntimeError):
                value = None
            # libtorrent represents an uninitialized immutable item as b"".
            op, result = "get", value if isinstance(value, bytes) and value else None
        elif isinstance(event, lt.dht_put_alert):
            op, result = "put", event.num_success
        else:
            return
        self.loop.call_soon_threadsafe(self._resolve, (op, str(event.target)), result)

    def _resolve(self, ident, result):
        # A public traversal may finish after the HTTP request timed out.
        # Keep verified pages so the next lookup can continue from this point.
        if ident[0] == "get" and result is not None and len(result) <= MAX_ITEM:
            key = bytes.fromhex(ident[1])
            if target(result) == key:
                self.cache[key] = result
                if len(self.cache) > 1024:
                    self.cache.popitem(last=False)
        future = self.pending.get(ident)
        if future and not future.done():
            future.set_result(result)

    async def request(self, key, data=None):
        ident = ("get" if data is None else "put", key.hex())
        future = self.pending[ident] = self.loop.create_future()
        try:
            if data is None:
                self.session.dht_get_immutable_item(lt.sha1_hash(key))
            elif str(self.session.dht_put_immutable_item(data)) != key.hex():
                raise RuntimeError("Unexpected BEP 44 key")
            return await asyncio.wait_for(future, 25 if data is None else 150)
        finally:
            self.pending.pop(ident, None)

    async def get(self, key):
        if key in self.cache:
            self.cache.move_to_end(key)
            return self.cache[key]
        try:
            return await self.request(key)
        except TimeoutError:
            return None

    async def find(self, query, root=None):
        """One bounded lookup across libraries. An explicit ID is still supported."""
        if not mask(words(query)):
            raise ValueError("Query too short")
        roots = [root] if root else self.roots()
        if not roots:
            return [], True, 0
        start = self.cursor % len(roots)
        selected = (roots[start:] + roots[:start])[:8]
        if not root:
            self.cursor = start + len(selected)
        reads = {}
        slots = asyncio.Semaphore(6)

        async def fetch(key):
            async with slots:
                return await self.get(key)

        async def shared(key):
            if key not in reads:
                if len(reads) >= 96:
                    return None
                reads[key] = asyncio.create_task(fetch(key))
            return await asyncio.shield(reads[key])

        tasks = [asyncio.create_task(lookup(k, query, shared)) for k in selected]
        partial = len(selected) != len(roots)
        found = {}
        try:
            done, pending = await asyncio.wait(tasks, timeout=29)
            partial |= bool(pending)
            for task in tasks:
                if task in done:
                    try:
                        hits, incomplete = task.result()
                    except (ValueError, RuntimeError):
                        if root:
                            raise
                        partial = True
                        continue
                    partial |= incomplete
                    for hit in hits:
                        found.setdefault(hit["infohash"], hit)
            return list(found.values())[:150], partial or len(found) > 150, len(selected)
        finally:
            jobs = tasks + list(reads.values())
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    async def publish(self, records):
        try:
            root, items = await asyncio.to_thread(snapshot, records)
            del records
        except ValueError as exc:
            self.state.update(status="error", error=str(exc))
            return
        while self.bootstrap is not None and not any(self.bootstrap.counts):
            self.state.update(status="starting")
            await asyncio.sleep(2)

        async def put(key):
            try:
                if await self.request(key, items[key]):
                    self.state["done"] += 1
                    return True
            except (TimeoutError, RuntimeError):
                log.debug("DHT search publication failed", exc_info=True)
            return False

        while True:
            self.state.update(status="publishing", done=0, total=len(items))
            remaining = list(items)
            while remaining:
                self.state.update(status="publishing")
                retry = []
                for start in range(0, len(remaining), 4):
                    batch = remaining[start:start+4]
                    results = await asyncio.gather(*(put(key) for key in batch))
                    retry.extend(k for k, ok in zip(batch, results) if not ok)
                    await asyncio.sleep(len(batch))
                remaining = retry
                if remaining:
                    self.state.update(status="retry")
                    await asyncio.sleep(60)
            self.state.update(status="ready", root=root.hex())
            await asyncio.sleep(3600)
