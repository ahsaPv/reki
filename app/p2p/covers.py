"""One verified BitTorrent piece per unique cover. No audio or HTTP proxy."""
import asyncio
import hashlib
import ipaddress
import io
import json
import logging
from pathlib import Path

import libtorrent as lt
from PIL import Image, ImageOps

from ..providers.storage import read_cover_from_file
from ..cover_id import valid_cover
from .ports import automatic_port

log = logging.getLogger(__name__)


def thumbnail(data):
    with Image.open(io.BytesIO(data)) as image:
        if image.width * image.height > 32_000_000:
            return None
        image.thumbnail((360, 360))
        rgb = ImageOps.exif_transpose(image).convert("RGB")
        for quality in (80, 60, 35):
            out = io.BytesIO()
            rgb.save(out, format="JPEG", quality=quality)
            if out.tell() <= 65536:
                return out.getvalue()


def descriptor(data):
    return f"{hashlib.sha1(data).hexdigest()}:{len(data)}"


def torrent(ref):
    # Reconstruct the entire metainfo locally. Neither a filename nor a
    # tracker URL can be supplied by a remote manifest.
    digest, length = ref.split(":")
    info = {"name": digest + "-" + length + ".jpg", "length": int(length),
            "piece length": 65536, "pieces": bytes.fromhex(digest)}
    return lt.torrent_info(lt.bencode({"info": info}))


class Covers:
    def __init__(self, client, directory):
        self.client = client
        self.root = Path(directory)
        self.root.mkdir(parents=True, exist_ok=True)
        self.handles = {}
        self.pending = {}
        self._lan = None
        self.limit = asyncio.Semaphore(6)

    def path(self, ref):
        return self.root / (ref.replace(":", "-") + ".jpg")

    def _add(self, ref, seed=False):
        if ref not in self.handles:
            ti = torrent(ref)
            params = lt.add_torrent_params()
            params.ti = ti
            params.save_path = str(self.root)
            params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
            if seed:
                params.flags |= lt.torrent_flags.seed_mode
            self.handles[ref] = self.client._session.add_torrent(params)
            self.client.cover_handles[str(ti.info_hashes().v1)] = self.handles[ref]
        return self.handles[ref]

    def _prepare(self, records, paths, index, seen):
        for rec in records:
            ih = rec["infohash"]
            path = Path(paths[ih])
            try:
                stamp = [path.parent.stat().st_mtime_ns, path.parent.parent.stat().st_mtime_ns]
                old = index.get(ih, {})
                ref = valid_cover(old.get("ref"))
                if old.get("stamp") != stamp or (ref and not self.path(ref).is_file()):
                    ref = None
                    art = read_cover_from_file(str(path))
                    if art:
                        key = hashlib.sha256(art[0]).digest()
                        if key not in seen:
                            jpeg = thumbnail(art[0])
                            if jpeg:
                                dest = self.path(descriptor(jpeg))
                                if not dest.exists() or dest.read_bytes() != jpeg:
                                    tmp = dest.with_suffix(".tmp")
                                    tmp.write_bytes(jpeg)
                                    tmp.replace(dest)
                                seen[key] = descriptor(jpeg)
                        ref = seen.get(key)
                    index[ih] = {"stamp": stamp, "ref": ref}
                if ref:
                    self._add(ref, seed=True)
                    rec["cover"] = ref
            except Exception:
                log.debug("Cover unavailable for %s", ih, exc_info=True)

    async def publish(self, records, paths):
        index_path = self.root / "index.json"
        try:
            index = json.loads(index_path.read_text("utf8"))
        except (OSError, ValueError):
            index = {}
        seen = {}
        for offset in range(0, len(records), 128):
            await asyncio.to_thread(self._prepare, records[offset:offset+128], paths, index, seen)
        tmp = index_path.with_suffix(".tmp")
        await asyncio.to_thread(tmp.write_text, json.dumps(index), "utf8")
        tmp.replace(index_path)
        if self.client.relay:
            self.client.relay.start({str(self.handles[ref].info_hashes().v1)
                                     for ref in {r.get("cover") for r in records} if ref in self.handles})
        log.info("Published %d distinct covers", len(self.handles))

    def _cached(self, ref):
        path = self.path(ref)
        try:
            if path.stat().st_size != int(ref.split(":")[1]):
                return None
            data = path.read_bytes()
            if descriptor(data) != ref:
                return None
            with Image.open(io.BytesIO(data), formats=["JPEG"]) as img:
                if max(img.size) <= 360:
                    img.verify()
                    return data, "image/jpeg"
        except (OSError, ValueError, Image.DecompressionBombError):
            return None

    async def get(self, ref, peers):
        ref = valid_cover(ref)
        if not ref:
            return None
        if ref not in self.pending:
            task = asyncio.create_task(self._fetch(ref, peers))
            self.pending[ref] = task
            task.add_done_callback(lambda _: self.pending.pop(ref, None))
        return await asyncio.shield(self.pending[ref])

    async def _local_peer(self, ref, peers):
        # A small TCP-only session keeps LAN image requests out of the
        # connection queue of a library with thousands of active torrents.
        if self._lan is None:
            interface = self.client.resolved_listen_interface or "127.0.0.1"
            self._lan = lt.session(dict(
                listen_interfaces=f"{interface}:{automatic_port(interface)}",
                enable_upnp=False, enable_natpmp=False,
                enable_dht=False, enable_lsd=False, enable_outgoing_utp=False,
                enable_incoming_tcp=False, enable_incoming_utp=False))
        params = lt.add_torrent_params()
        params.ti = torrent(ref)
        params.save_path = str(self.root / "incoming")
        params.flags &= ~(lt.torrent_flags.paused | lt.torrent_flags.auto_managed)
        handle = self._lan.add_torrent(params)
        try:
            for peer in peers:
                handle.connect_peer(peer)
            temp = self.root / "incoming" / self.path(ref).name
            for _ in range(40):
                if handle.have_piece(0) and temp.is_file():
                    data = await asyncio.to_thread(temp.read_bytes)
                    if descriptor(data) == ref:
                        self.path(ref).write_bytes(data)
                        return await asyncio.to_thread(self._cached, ref)
                await asyncio.sleep(.075)
        finally:
            self._lan.remove_torrent(handle, lt.options_t.delete_files)

    async def _fetch(self, ref, peers):
        async with self.limit:
            cached = await asyncio.to_thread(self._cached, ref)
            if cached:
                return cached
            lan = [p for p in peers if ipaddress.ip_address(p[0]).is_private]
            if lan and self.client.resolved_listen_interface and ref not in self.handles:
                cached = await self._local_peer(ref, lan)
                if cached:
                    return cached
            handle = self._add(ref)
            try:
                ih = str(handle.info_hashes().v1)
                if self.client.relay:
                    self.client.relay.request(ih)
                handle.set_piece_deadline(0, 1000)
                for tick in range(80):
                    if tick in (0, 5, 35):
                        for peer in peers:
                            try:
                                if ipaddress.ip_address(peer[0]).is_private:
                                    handle.connect_peer(peer, 0, 0)
                                else:
                                    handle.connect_peer(peer)
                            except (ValueError, RuntimeError):
                                continue
                    if handle.have_piece(0):
                        cached = await asyncio.to_thread(self._cached, ref)
                        if cached:
                            return cached
                    await asyncio.sleep(.1)
            finally:
                # A failed lookup must not leave a permanent background download.
                if self.client._session and handle.is_valid() and not handle.have_piece(0):
                    status = handle.status()
                    log.warning("Cover timeout: %s (%s, %d peers)", ref, status.state, status.num_peers)
                    self.client.cover_handles.pop(str(handle.info_hashes().v1), None)
                    self.client._session.remove_torrent(handle)
                    self.handles.pop(ref, None)
