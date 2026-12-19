"""Application configuration: ``config.ini`` in the node's base directory.

Priority for every setting: code default < config.ini < environment variable.
The file is optional; an empty value falls through to the next level, so the
shipped file can keep only the lines you actually want to override. Relative
paths in the file are resolved against the node's base directory.

Environment variables still work (same names as before) — that is the
convenient way to run several nodes on one machine; each node directory may
also carry its own config.ini.

Kept dependency-free (stdlib configparser) and tiny.
"""

from __future__ import annotations

import configparser
import os
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _read_ini(base_dir: Path) -> dict:
    """Parse config.ini into {section: {key: value}}; errors never crash."""
    parser = configparser.ConfigParser(interpolation=None)
    path = Path(base_dir) / "config.ini"
    try:
        parser.read(path, encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except Exception as exc:
        print(f"[config] ignoring unreadable {path}: {exc}", file=sys.stderr)
        return {}
    try:
        return {section: dict(parser.items(section)) for section in parser.sections()}
    except Exception as exc:
        print(f"[config] ignoring malformed {path}: {exc}", file=sys.stderr)
        return {}


def _val(ini: dict, section: str, key: str, env: str) -> str:
    """First non-empty value: env var, then config.ini, else ''."""
    raw = (os.environ.get(env) or "").strip()
    if raw:
        return raw
    return (ini.get(section, {}).get(key) or "").strip()


def _path(raw: str, fallback: Path, base: Path) -> Path:
    """Resolved path: raw value (relative -> base dir) or fallback."""
    p = Path(raw) if raw else fallback
    return p if p.is_absolute() else base / p


def _num(raw: str, default, cast=float):
    try:
        return cast(raw) if raw else default
    except (TypeError, ValueError):
        print(f"[config] bad number {raw!r}, using {default}", file=sys.stderr)
        return default


class Settings:
    def __init__(self) -> None:
        # Base dir: env > config.ini at the project root > project root.
        # The full config is then read from that base dir, so a copied node
        # directory is self-contained.
        root_ini = _read_ini(_PROJECT_ROOT)
        base = _val(root_ini, "paths", "base_dir", "REKI_BASE_DIR")
        self.base_dir: Path = _path(base, _PROJECT_ROOT, _PROJECT_ROOT)

        ini = _read_ini(self.base_dir)

        data_dir = _val(ini, "paths", "data_dir", "REKI_DATA_DIR")
        self.data_dir: Path = _path(data_dir, self.base_dir / "data", self.base_dir)

        db_path = _val(ini, "paths", "db_path", "REKI_DB_PATH")
        self.db_path: Path = _path(db_path, self.data_dir / "tracks.db", self.base_dir)

        # Which provider implementation to load. "local" (default) or "p2p".
        self.storage_provider: str = (
            _val(ini, "providers", "storage", "STORAGE_PROVIDER") or "local"
        )
        self.catalog_provider: str = (
            _val(ini, "providers", "catalog", "CATALOG_PROVIDER") or "local"
        )
        self.similarity_provider: str = (
            _val(ini, "providers", "similarity", "SIMILARITY_PROVIDER") or "local"
        )

        # Paths to merged embeddings (built by merge.py).
        emb = _val(ini, "paths", "embeddings", "REKI_EMBEDDINGS")
        self.embeddings_path: Path = _path(emb, self.data_dir / "embeddings.npy", self.base_dir)
        ids = _val(ini, "paths", "ids", "REKI_IDS")
        self.ids_path: Path = _path(ids, self.data_dir / "ids.npy", self.base_dir)

        # Default user bootstrap (single-user mode).
        self.default_username: str = (
            _val(ini, "subsonic", "username", "SUBSONIC_USERNAME") or "admin"
        )
        self.default_password: str = (
            _val(ini, "subsonic", "password", "SUBSONIC_PASSWORD") or "admin"
        )

        # API protocol version this server implements.
        self.api_version: str = "1.16.1"

        # --- P2P mode (only active when a provider name is "p2p") ---------
        cache_dir = _val(ini, "p2p", "cache_dir", "REKI_P2P_CACHE_DIR")
        self.p2p_cache_dir: Path = _path(
            cache_dir, self.data_dir / "p2p_cache", self.base_dir
        )
        # Central tracker (manifest catalog + peer registry).
        self.tracker_url: str = (
            _val(ini, "p2p", "tracker_url", "REKI_TRACKER_URL") or "http://localhost:9000"
        )
        # Standard BitTorrent tracker announce URL (peer discovery for data
        # transfer); every node in the network uses the same one.
        self.p2p_bt_tracker: str = (
            _val(ini, "p2p", "bt_tracker", "REKI_P2P_BT_TRACKER")
            or "http://192.168.1.104:6969/announce"
        ).strip()
        self.dht_search = _val(ini, "p2p", "dht_search", "REKI_DHT_SEARCH").lower() or "off"
        if self.dht_search not in ("off", "read", "publish"):
            raise ValueError("dht_search must be off, read or publish")
        if self.dht_search != "off":
            if self.storage_provider != "p2p" or self.catalog_provider != "p2p":
                raise ValueError("DHT search requires storage = p2p and catalog = p2p")
            self.tracker_url = self.p2p_bt_tracker = ""
        # Torrent listen port (each node on one machine needs its own).
        self.p2p_port: int = int(_num(_val(ini, "p2p", "port", "REKI_P2P_PORT"), 6881, int))
        # Address other nodes should dial to reach this node's torrent port.
        # Empty = the tracker records the source IP it sees. Set this when the
        # node sits behind NAT/VPN so the seen source address is not dialable
        # (e.g. a VPN tunnel or Docker bridge IP).
        self.p2p_announce_ip: str = (
            _val(ini, "p2p", "announce_ip", "REKI_P2P_ANNOUNCE_IP") or ""
        ).strip()
        # Seconds between manifest pushes/pulls from the tracker.
        self.p2p_sync_interval: float = _num(
            _val(ini, "p2p", "sync_interval", "REKI_P2P_SYNC_INTERVAL"), 60.0
        )
        # Local interface to bind outgoing peer connections and tracker
        # announces to. Empty = auto-detect the default-route interface to
        # the BitTorrent tracker. Set explicitly when the auto-detection
        # picks the wrong adapter (e.g. several default routes).
        self.p2p_outgoing_interface: str = (
            _val(ini, "p2p", "outgoing_interface", "REKI_P2P_OUTGOING_INTERFACE") or ""
        ).strip()
        # Listen for inbound peer connections on the detected uplink instead
        # of 0.0.0.0. This also collapses tracker announces to a single
        # endpoint: with 0.0.0.0 libtorrent announces from every adapter
        # (Docker/WSL/link-local included) and the dead ones stall the
        # tracker reply by seconds. Disable (0) only when peers dial this
        # node on an interface that does not own the default route.
        raw_listen = _val(ini, "p2p", "listen_on_uplink", "REKI_P2P_LISTEN_ON_UPLINK").strip().lower()
        self.p2p_listen_on_uplink: bool = raw_listen not in ("0", "false", "no", "off")
        # BEP 55 uses uTP. libtorrent tries uTP first
        # and waits out its ~3.5s connect timeout before falling back to
        # TCP; against nodes whose UDP is filtered this adds seconds to
        # every download start. Inbound uTP stays enabled regardless.
        self.p2p_outgoing_utp: bool = _val(
            ini, "p2p", "outgoing_utp", "REKI_P2P_OUTGOING_UTP"
        ).strip().lower() not in ("0", "false", "no", "off")
        # Write a per-download timing CSV (libtorrent alert log) under
        # data/timing/ — diagnostics for download-start latency.
        self.p2p_timing_log: bool = _val(
            ini, "p2p", "timing_log", "REKI_P2P_TIMING_LOG"
        ).strip().lower() in ("1", "true", "yes", "on")


settings = Settings()
