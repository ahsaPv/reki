"""P2P runtime wiring: singletons shared by provider factories and lifespan."""

from __future__ import annotations

from ..config import settings
from .cache_index import CacheIndex
from .relay import Relay
from .sync import P2PSync
from .timing import TimingProbe
from .torrent_client import TorrentClient


class P2PRuntime:
    """Owns the torrent session, the cache index and the manifest sync loop."""

    def __init__(self) -> None:
        # Optional per-download latency diagnostics (CSV under data/timing/).
        self.timing = (
            TimingProbe(settings.data_dir / "timing") if settings.p2p_timing_log else None
        )
        self.client = TorrentClient(
            listen_port=settings.p2p_port,
            bt_tracker=settings.p2p_bt_tracker,
            announce_ip=settings.p2p_announce_ip,
            outgoing_interface=settings.p2p_outgoing_interface,
            listen_on_uplink=settings.p2p_listen_on_uplink,
            outgoing_utp=settings.p2p_outgoing_utp,
            timing_probe=self.timing,
            dht_cache=settings.data_dir / "dht.routes",
        )
        self.client.relay = Relay(self.client, settings.tracker_url)
        self.cache = CacheIndex(settings.p2p_cache_dir)
        self.sync = P2PSync(
            client=self.client,
            db_path=settings.db_path,
            data_dir=settings.data_dir,
            cache_dir=settings.p2p_cache_dir,
            tracker_url=settings.tracker_url,
            sync_interval=settings.p2p_sync_interval,
            announce_ip=settings.p2p_announce_ip,
        )
        self._started = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.client.start()
        # Re-seed tracks downloaded in previous runs (best effort).
        for infohash, save_dir, torrent_path in self.cache.for_reseed():
            self.client.seed_downloaded(infohash, str(save_dir), torrent_path)
        await self.sync.start()
        self.client.relay.start(self.sync.own_infohashes)

    async def stop(self) -> None:
        await self.sync.stop()
        await self.client.relay.stop()
        self.client.stop()
        if self.timing is not None:
            self.timing.close()
            self.timing = None
        self._started = False


runtime = P2PRuntime()


def get_runtime() -> P2PRuntime:
    return runtime
