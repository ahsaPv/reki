"""Torrent wrapper over libtorrent for the reki P2P mode.

One libtorrent session per node. Own files are turned into single-file
torrents (fixed piece size so identical audio files on different nodes get
identical infohashes) and kept seeding; foreign tracks are downloaded by
infohash into a caller-provided directory.

Peer discovery for data transfer is handled by the standard BitTorrent
tracker: every torrent announces to the tracker URL taken from the config
(torrents are deliberately not marked private, see _build_torrent), and
downloads start sequentially so playback can begin after the first piece
arrives. Startup latency is minimized three ways: announces and outgoing
peer connections are bound to the single default-route interface (a
multi-homed host otherwise stalls announcing from dead interfaces), peers
known to the search/manifest layer are dialed directly via connect_peer()
in parallel with the announce, and force_reannounce() skips any announce
interval after add_torrent().
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import socket
import threading
import time
import urllib.parse
import urllib.request
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import libtorrent as lt

from .timing import TimingProbe
from .ports import automatic_port
from .dht import ROUTERS, RoutingCache, Bootstrap, DHT_PACKET

# Fixed piece size: deterministic torrent creation for identical files.
PIECE_SIZE = 262144
# Fixed creator string so it does not leak into infohash differences.
CREATOR = "reki"
# get_peers replies use dht_operation, unlike BEP 44 results and live nodes.
ALERT_MASK = (lt.default_settings()["alert_mask"]
              | int(lt.alert.category_t.status_notification)
              | int(lt.alert.category_t.dht_notification)
              | int(lt.alert.category_t.dht_operation_notification))


class TorrentClient:
    """Owns the single libtorrent session of this node."""

    def __init__(
        self,
        listen_port: int = 6881,
        bt_tracker: str = "",
        announce_ip: str = "",
        outgoing_interface: str = "",
        listen_on_uplink: bool = True,
        outgoing_utp: bool = True,
        timing_probe: TimingProbe | None = None,
        dht_cache: Path | None = None,
    ):
        self.routing = RoutingCache(dht_cache)
        self.bootstrap = Bootstrap()
        self._dht_retry_at: dict[str, float] = {}
        self._listen_port = int(listen_port)
        self.last_routes = {}
        self.relay = None
        # Standard BitTorrent tracker announce URL; empty = announce only
        # via DHT/LSD (no tracker in metainfo or magnet links).
        self.bt_tracker = (bt_tracker or "").strip()
        # Externally reachable address the tracker should record for this node.
        # Empty = let libtorrent announce whatever the outgoing route shows,
        # which is wrong behind NAT/hairpin (the tracker then stores the
        # gateway/private address and no peer can dial back). Accepts "ip" or
        # "ip:port"; must be a PUBLIC address, never a LAN one.
        self.announce_ip = (announce_ip or "").strip()
        # Local interface to bind outgoing connections/announces to. Empty =
        # auto-detect the default-route interface to the tracker. On a
        # multi-homed machine (WSL/Docker/VPN/link-local) leaving this to
        # libtorrent means announcing from every interface at once; dead ones
        # fail with retry backoff and delay the tracker reply by seconds.
        self.outgoing_interface = (outgoing_interface or "").strip()
        # Also listen on the detected uplink (instead of 0.0.0.0): collapses
        # tracker announces to a single, always-working endpoint.
        self.listen_on_uplink = bool(listen_on_uplink)
        # Outgoing uTP connections (inbound uTP is unaffected). libtorrent
        # dials uTP first and waits out its ~3.5s connect timeout before
        # falling back to TCP; against UDP-filtered peers that penalty hits
        # every download start. Leave enabled for BEP 55.
        self.outgoing_utp = bool(outgoing_utp)
        self.resolved_outgoing_interface: str = ""
        self.resolved_listen_interface: str = ""
        # Optional diagnostics sink (see app.p2p.timing); None = disabled.
        self._probe = timing_probe
        self.search = None
        self._session: lt.session | None = None
        self._handles: dict[str, lt.torrent_handle] = {}
        self.cover_handles = {}
        self._pump_stop: threading.Event | None = None
        self._pump_thread: threading.Thread | None = None

    def _announce_settings(self) -> dict:
        """libtorrent settings that pin the address advertised to trackers.

        Multi-homed nodes otherwise announce from every interface (loopback,
        link-local, Docker/WSL, Hyper-V) and the tracker ends up storing a
        non-dialable peer address. Setting ``announce_ip`` forces one address.
        """
        if not self.announce_ip:
            return {}
        raw = self.announce_ip.strip().strip("[]")
        try:
            ipaddress.ip_address(raw)
            return {"announce_ip": raw}
        except ValueError:
            pass
        host, sep, port = raw.rpartition(":")
        host = host.strip("[]")
        if not (sep and port.isdigit()):
            return {}
        try:
            ipaddress.ip_address(host)
        except ValueError:
            # Only IP literals are valid for libtorrent's announce_ip; ignore
            # a malformed value instead of failing the whole session.
            return {}
        return {"announce_ip": host, "announce_port": int(port)}

    def _resolve_outgoing_interface(self) -> str:
        """Local interface to bind outgoing connections and announces to.

        A multi-homed node (WSL/Docker/VPN/link-local adapters) otherwise
        announces from every interface at once: dead ones fail immediately or
        hang until TCP timeout, and libtorrent's retry backoff delays the
        tracker reply by seconds. Detection order:

        1. explicit ``outgoing_interface`` config value;
        2. the interface owning the default route (Windows: ``route print``,
           Linux: ``/proc/net/route``) — the real internet uplink, which on
           Docker Desktop machines is NOT what a bare UDP connect reports
           (Docker's metric-0 NAT routes cover almost all destinations);
        3. a UDP connect to the tracker host (kernel route lookup);
        4. none (previous behavior).
        """
        raw = self.outgoing_interface.strip()
        if raw:
            return raw
        host = urlparse(self.bt_tracker).hostname if self.bt_tracker else ""
        detectors = [self._default_route_interface]
        if host:
            detectors.append(self._udp_connect_interface)
        elif not self.listen_on_uplink:
            return ""
        for detector in detectors:
            try:
                iface = detector(host)
            except Exception:
                iface = ""
            if iface:
                return iface
        return ""

    @staticmethod
    def _default_route_interface(_tracker_host: str) -> str:
        """IP of the interface owning the 0.0.0.0/0 default route."""
        if os.name == "nt":
            return TorrentClient._windows_default_route()
        return TorrentClient._linux_default_route()

    @staticmethod
    def _windows_default_route() -> str:
        import re
        import subprocess

        out = subprocess.run(
            ["route", "print", "-4"],
            capture_output=True,
            text=True,
            timeout=5,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        best: tuple[int, str] | None = None
        for line in out.splitlines():
            m = re.match(
                r"^\s*0\.0\.0\.0\s+0\.0\.0\.0\s+(\d{1,3}(?:\.\d{1,3}){3})"
                r"\s+(\d{1,3}(?:\.\d{1,3}){3})\s+(\d+)\s*$",
                line,
            )
            if not m:
                continue
            iface_ip, metric = m.group(2), int(m.group(3))
            if best is None or metric < best[0]:
                best = (metric, iface_ip)
        return best[1] if best else ""

    @staticmethod
    def _linux_default_route() -> str:
        import fcntl
        import struct

        with open("/proc/net/route", "r") as f:
            for line in f.readlines()[1:]:
                parts = line.split()
                if len(parts) > 1 and parts[1] == "00000000":
                    ifname = parts[0]
                    break
            else:
                return ""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            packed = struct.pack("256s", ifname[:15].encode("utf-8"))
            ip = socket.inet_ntoa(fcntl.ioctl(s.fileno(), 0x8915, packed)[20:24])
        except Exception:
            return ""
        finally:
            s.close()
        return ip

    def _udp_connect_interface(self, tracker_host: str) -> str:
        """Source IP the kernel picks for the tracker host (UDP connect)."""
        try:
            infos = socket.getaddrinfo(tracker_host, None, socket.AF_INET, socket.SOCK_DGRAM)
            tracker_ip = infos[0][4][0] if infos else ""
        except Exception:
            return ""
        if not tracker_ip:
            return ""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((tracker_ip, 6969))
            local = s.getsockname()[0]
        except Exception:
            return ""
        finally:
            s.close()
        return local if local and local != "0.0.0.0" else ""

    def _pump_alerts(self) -> None:
        """Drain libtorrent alerts in the background and feed the probe.

        pop_alerts() must be called regularly or the alert queue grows and
        the process leaks memory; this thread is also what makes timing
        diagnostics possible without touching the asyncio loop.
        """
        while self._session is not None and not self._pump_stop.is_set():
            try:
                self._session.wait_for_alert(100)  # int milliseconds
                alerts = self._session.pop_alerts()
            except Exception:
                if self._pump_stop.wait(0.2):
                    break
                continue
            probe = self._probe
            search = self.search
            if search is not None:
                for event in alerts:
                    search.alert(event)
            session = self._session
            if session is not None:
                self.routing.maintain(session, live4=self.bootstrap.counts[0])
                try:
                    for event in alerts:
                        self.bootstrap.receive(event)
                    self.bootstrap.advance(session, self.routing.counts, self._probe is not None)
                except RuntimeError:
                    if self._pump_stop.is_set():
                        break
            if probe is not None:
                for alert in alerts:
                    try:
                        probe.on_alert(alert)
                    except Exception:
                        continue

    # -- lifecycle ------------------------------------------------------------

    @property
    def listen_port(self) -> int:
        return self._listen_port

    def session_port(self) -> int:
        return self._session.listen_port() if self._session is not None else 0

    def start(self) -> None:
        if self._session is not None:
            return
        iface = self._resolve_outgoing_interface()
        listen_ip = ""
        if self.listen_on_uplink and iface:
            listen_ip = iface
        dual_stack = socket.has_ipv6 and not self.outgoing_interface and not self.bt_tracker
        port = self._listen_port or automatic_port(listen_ip, dual_stack=dual_stack)
        listen = f"{listen_ip or '0.0.0.0'}:{port}"
        if dual_stack:
            listen += f",[::]:{port}"
        session_settings: dict[str, Any] = {
            # A specific uplink (when detected) keeps the announce endpoint
            # list to one working interface; 0.0.0.0 makes libtorrent
            # announce from every adapter and stall on the dead ones.
            "listen_interfaces": listen,
            "alert_mask": ALERT_MASK,
            "enable_dht": True,
            "dht_bootstrap_nodes": ",".join(f"{host}:{number}" for host, number in ROUTERS),
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            # See outgoing_utp docstring: TCP-first dialing saves the ~3.5s
            # uTP connect timeout on UDP-filtered peers.
            "enable_outgoing_utp": self.outgoing_utp,
            "enable_incoming_utp": True,
            "user_agent": "reki/0.1",
            # Internal controlled network: bound the wait on dead peers from
            # the tracker's peer list (the 30s default is far too patient).
            "peer_connect_timeout": 4,
            # The default 60s reconnect floor exceeds our playback deadline.
            "min_reconnect_time": 3,
            "utp_num_resends": 8,
            # Downloads are started programmatically and often in parallel;
            # the default active_downloads=3 makes the auto-manage scheduler
            # queue every further torrent behind the first ones.
            "active_downloads": 200,
            "active_seeds": 200,
            "active_limit": 500,
            "connections_limit": 500,
        }
        if iface and not dual_stack:
            session_settings["outgoing_interfaces"] = iface
            self.resolved_outgoing_interface = iface
        if listen_ip:
            self.resolved_listen_interface = listen_ip
        session_settings.update(self._announce_settings())
        self.routing.reset()
        self.bootstrap = Bootstrap()
        if "[::]" in listen:
            self.bootstrap.collecting = True
            session_settings["alert_mask"] |= DHT_PACKET
        routes = self.routing.load()
        if routes:
            params = lt.read_session_params({b"dht state": routes})
            params.settings = session_settings
            self._session = lt.session(params)
        else:
            self._session = lt.session(session_settings)
        # One session for the whole process life: downloads are added via
        # add_torrent()/remove_torrent(), never by recreating the session.
        self._pump_stop = threading.Event()
        self._pump_thread = threading.Thread(
            target=self._pump_alerts, daemon=True, name="lt-alerts"
        )
        self._pump_thread.start()

    def stop(self) -> None:
        session = self._session
        self._session = None
        self._handles.clear()
        self._dht_retry_at.clear()
        self.cover_handles.clear()
        if self._pump_stop is not None:
            self._pump_stop.set()
        if self._pump_thread is not None:
            self._pump_thread.join(timeout=1.0)
            self._pump_thread = None
        if session is not None:
            if self.routing.path:
                self.routing.maintain(session, closing=True)
            session.pause()

    def hashes_for(self, ih: str) -> dict:
        handle = self._handles.get(ih)
        if handle is None or not hasattr(handle, "info_hashes"):
            return {}
        hashes = handle.info_hashes()
        return {"v1": str(hashes.v1) if hashes.has_v1() else "",
                "v2": str(hashes.v2) if hashes.has_v2() else ""}

    def _magnet(self, infohash: str, record: dict | None = None) -> str:
        # Legacy Reki IDs may be a truncated v2 digest. Keep that ID stable
        # while supplying both wire hashes for a hybrid torrent handshake.
        v1 = str((record or {}).get("v1") or "").lower()
        v2 = str((record or {}).get("v2") or "").lower()
        if re.fullmatch("[0-9a-f]{64}", v2) and v2[:40] == infohash:
            magnet = f"magnet:?xt=urn:btmh:1220{v2}"
            if re.fullmatch("[0-9a-f]{40}", v1):
                magnet += f"&xt=urn:btih:{v1}"
        else:
            magnet = f"magnet:?xt=urn:btih:{infohash}"
        if self.bt_tracker:
            magnet += f"&tr={self.bt_tracker}"
        return magnet

    def _trackers(self) -> list[str]:
        """Tracker announce URLs to attach to every torrent added to the session.

        Applied even to cached metainfo built before the tracker setting
        existed (adding a tracker does not change the infohash).
        """
        return [self.bt_tracker] if self.bt_tracker else []

    # -- session helpers --------------------------------------------------------

    def add_dht_nodes(self, nodes) -> None:
        """Bootstrap the DHT routing table with known nodes [(ip, port), ...]."""
        if self._session is None:
            return
        for ip, port in nodes:
            try:
                self._session.add_dht_node((str(ip), int(port)))
            except Exception:
                continue

    def attach_peers(self, peers) -> int:
        """Dial known (ip, port) endpoints from every torrent handle.

        Seeds normally wait for inbound connections, but when this node is
        only reachable in the outbound direction (NAT, VPN tunnel), the seeder
        must open the connection to the leecher itself. libtorrent dedupes
        endpoints per torrent, so re-attaching on every sync cycle is cheap.
        Returns the number of successful attach calls.
        """
        if self._session is None or not peers:
            return 0
        endpoints = [(str(ip), int(port)) for ip, port in peers]
        attached = 0
        for handle in list(self._handles.values()):
            for ep in endpoints:
                try:
                    handle.connect_peer(ep)
                    attached += 1
                except Exception:
                    continue
        return attached

    def attach_peers_to(self, infohash: str, peers) -> int:
        """Dial known (ip, port) endpoints for one torrent handle.

        Used to feed endpoints learned from the search/manifest layer into a
        freshly added download without waiting for the tracker announce.
        """
        if self._session is None or not peers:
            return 0
        key = str(infohash).lower()
        handle = self._handles.get(key) or self.cover_handles.get(key)
        if handle is None:
            return 0
        attached = 0
        for ip, port in peers:
            try:
                handle.connect_peer((str(ip), int(port)))
                attached += 1
            except Exception:
                continue
        return attached

    def session_debug(self) -> dict:
        """Small read-only session snapshot for the status page (no secrets)."""
        if self._session is None:
            return {}
        out: dict[str, Any] = {}
        out["dht_routes4"], out["dht_routes6"] = self.routing.counts
        out["dht_live4"], out["dht_live6"] = self.bootstrap.counts
        out["dht_retries"] = self.routing.retries
        out["dht_restarts"] = self.routing.restarts
        try:
            ss = self._session.status()
            out["dht_nodes"] = int(getattr(ss, "dht_nodes", 0) or 0)
            out["dht_torrents"] = int(getattr(ss, "dht_torrents", 0) or 0)
        except Exception:
            pass
        return out

    def tracker_scrape(self, infohash: str) -> dict:
        """Ask the BitTorrent tracker (scrape) how many seeders/leechers it sees.

        This is the ground truth for 'does the tracker know a seed for this
        infohash at all': 0 seeders means the remote seed never announced,
        while >=1 seed with 0 connected peers is a connectivity/NAT problem.
        """
        if not self.bt_tracker:
            return {}
        raw = bytes.fromhex(str(infohash).lower())
        url = self.bt_tracker.replace("/announce", "/scrape")
        sep = "&" if "?" in url else "?"
        query = urllib.parse.quote(raw, safe="")
        try:
            req = urllib.request.Request(f"{url}{sep}info_hash={query}", method="GET")
            with urllib.request.urlopen(req, timeout=4.0) as resp:
                data = lt.bdecode(resp.read())
        except Exception:
            return {}
        try:
            files = data.get(b"files") or {}
            info = files.get(raw) or {}
            return {
                "seeders": int(info.get(b"complete") or 0),
                "leechers": int(info.get(b"incomplete") or 0),
                "downloaded": int(info.get(b"downloaded") or 0),
            }
        except Exception:
            return {}

    # -- creating / seeding -----------------------------------------------------

    def _build_torrent(self, file_path: str) -> tuple[str, dict]:
        """Create single-file torrent metainfo; returns (infohash, metainfo dict).

        Deliberately NOT marked private: the 'private' flag is part of the info
        dictionary and changes the infohash, while the 1639 torrents already
        cached across the network were built without it. Mixing both would give
        the same file two infohashes and break seed discovery; peer discovery
        is handled by the tracker instead.
        """
        file_path = str(file_path)
        parent = str(Path(file_path).parent)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            fs = lt.file_storage()
            lt.add_files(fs, file_path)
            t = lt.create_torrent(fs, PIECE_SIZE)
            t.set_creator(CREATOR)
            if self.bt_tracker:
                t.add_tracker(self.bt_tracker)  # Tie to our BitTorrent tracker.
            lt.set_piece_hashes(t, parent)
            metainfo = t.generate()
        infohash = str(lt.torrent_info(metainfo).info_hash()).lower()
        if not self.bt_tracker:
            nodes = self.bootstrap.closest(infohash)
            if nodes:
                metainfo[b"nodes"] = nodes
        return infohash, metainfo

    def create_torrent(self, file_path: str) -> str:
        """Build a torrent for a local file and return its infohash.

        Blocking: reads the whole file to compute piece hashes. Call from a
        worker thread for large libraries.
        """
        if self._session is None:
            raise RuntimeError("torrent session not started")
        return self._build_torrent(file_path)[0]

    def seed(self, file_path: str, torrent_dir: str | None = None) -> str:
        """Add a local file to the session as a seed and return its infohash.

        Uses seed_mode (skip hash check) since the node owns the file. If
        ``torrent_dir`` is given, the metainfo is saved as
        ``<infohash>.torrent`` there so later starts can skip re-hashing.
        """
        if self._session is None:
            raise RuntimeError("torrent session not started")
        file_path = str(file_path)
        infohash, metainfo = self._build_torrent(file_path)
        existing = self._handles.get(infohash)
        if existing is None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ti = lt.torrent_info(metainfo)
                handle = self._session.add_torrent(
                    {
                        "ti": ti,
                        "save_path": str(Path(file_path).parent),
                        "flags": lt.torrent_flags.seed_mode,
                        "trackers": self._trackers(),
                    }
                )
            self._handles[infohash] = handle
        if torrent_dir:
            try:
                Path(torrent_dir).mkdir(parents=True, exist_ok=True)
                out = Path(torrent_dir) / f"{infohash}.torrent"
                out.write_bytes(lt.bencode(metainfo))
            except Exception:
                pass
        return infohash

    def seed_torrent_cache(self, torrent_path: str, save_path: str) -> str | None:
        """Re-seed a local file from a cached ``.torrent`` file (fast start).

        Returns the infohash or None if the cached metainfo is unusable.
        """
        if self._session is None:
            raise RuntimeError("torrent session not started")
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                ti = self._read_metainfo(torrent_path)
        except Exception:
            return None
        infohash = str(ti.info_hash()).lower()
        if infohash in self._handles:
            return infohash
        try:
            handle = self._session.add_torrent(
                {
                    "ti": ti,
                    "save_path": str(save_path),
                    "flags": lt.torrent_flags.seed_mode,
                    "trackers": self._trackers(),
                }
            )
        except Exception:
            return None
        self._handles[infohash] = handle
        return infohash

    def _read_metainfo(self, path):
        if self.bt_tracker:
            return lt.torrent_info(str(path))
        # A previous run in tracker mode may have persisted announce URLs.
        meta = lt.bdecode(Path(path).read_bytes())
        meta.pop(b"announce", None)
        meta.pop(b"announce-list", None)
        return lt.torrent_info(meta)

    def seed_downloaded(
        self, infohash: str, save_path: str, torrent_path: str | None = None
    ) -> bool:
        """Re-seed a previously downloaded file (e.g. after a node restart).

        Prefers the saved metainfo file (magnet-only adds cannot serve
        metadata, so they cannot actually seed). libtorrent hash-checks the
        existing data and starts seeding.
        """
        if self._session is None:
            raise RuntimeError("torrent session not started")
        infohash = infohash.lower()
        if infohash in self._handles:
            return True
        ti = None
        if torrent_path and os.path.isfile(str(torrent_path)):
            try:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    ti = self._read_metainfo(torrent_path)
            except Exception:
                ti = None
        try:
            if ti is not None:
                handle = self._session.add_torrent(
                    {"ti": ti, "save_path": str(save_path), "trackers": self._trackers()}
                )
            else:
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                atp = lt.parse_magnet_uri(self._magnet(infohash))
                atp.save_path = str(save_path)
                handle = self._session.add_torrent(atp)
        except Exception:
            return False
        self._handles[infohash] = handle
        return True

    def export_metainfo(self, infohash: str) -> bytes | None:
        """Bencoded single-file metainfo for a handle in the session (or None)."""
        handle = self._handles.get(infohash.lower())
        if handle is None:
            return None
        try:
            torrent = handle.torrent_file()
            if torrent is None:
                return None
            nodes = self.bootstrap.closest(infohash) if not self.bt_tracker else []
            extra = b"5:nodes" + lt.bencode(nodes) if nodes else b""
            return b"d4:info" + torrent.info_section() + extra + b"e"
        except Exception:
            return None

    # -- downloading --------------------------------------------------------------

    async def download(
        self,
        infohash: str,
        save_dir: str,
        peers: list[tuple[str, int]] | None = None,
        timeout: float = 600.0,
        record: dict | None = None,
    ) -> Path:
        """Download a torrent by infohash into ``save_dir`` and return the
        path of the downloaded file.

        Waits only until the first piece is available (sequential download),
        which is enough for the player to start streaming the file. Raises
        TimeoutError/RuntimeError on failure.
        """
        if self._session is None:
            raise RuntimeError("torrent session not started")
        infohash = infohash.lower()
        save_dir = str(save_dir)
        os.makedirs(save_dir, exist_ok=True)
        if self._probe is not None:
            self._probe.mark_request(infohash)

        handle = self._handles.get(infohash)
        if handle is None:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                atp = lt.parse_magnet_uri(self._magnet(infohash, record))
            atp.save_path = save_dir
            handle = self._session.add_torrent(atp)
            self._handles[infohash] = handle
            # The search/manifest layer may already know which nodes seed
            # this track: dial them immediately, in parallel with the
            # announce, instead of waiting for the tracker round-trip.
            if peers:
                for ip, port in peers:
                    try:
                        handle.connect_peer((str(ip), int(port)))
                    except Exception:
                        continue
            # Do not wait for any announce interval: announce right away.
            # libtorrent merges this with the initial announce of a freshly
            # added torrent, so no duplicate announce is generated.
            try:
                handle.force_reannounce()
            except Exception:
                pass
        # Stream-friendly: fetch pieces in order so playback can start early.
        handle.set_flags(lt.torrent_flags.sequential_download)
        if self.relay:
            self.relay.request(infohash)

        deadline = time.monotonic() + max(0.0, timeout)
        retry = time.monotonic() + 8
        # Wait only for the first piece; the player streams the rest.
        while not handle.have_piece(0):
            err = str(handle.status().error or "")
            if err:
                raise RuntimeError(f"torrent download failed for {infohash}: {err}")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"torrent download timed out for {infohash}")
            if time.monotonic() >= retry:
                self.resume_peers(infohash, stalled=True)
                self.attach_peers_to(infohash, peers or [])
                retry = time.monotonic() + 8
            await asyncio.sleep(0.1)  # short poll: start playback as soon as possible

        self.connection_type(infohash)
        torrent = handle.torrent_file()
        if torrent is None:
            raise RuntimeError(f"torrent metadata unavailable for {infohash}")
        files = torrent.files()
        if files.num_files() < 1:
            raise RuntimeError(f"torrent has no files: {infohash}")
        # reki torrents are single-file; still, resolve the first file safely.
        rel = files.file_path(0)
        path = Path(save_dir) / rel
        if not path.is_file():
            raise RuntimeError(f"downloaded file missing: {path}")
        return path

    # -- streaming reads ----------------------------------------------------------

    def connection_type(self, ih):
        handle = self._handles.get(ih)
        if not handle:
            return None
        try:
            peers = [p for p in handle.get_peer_info() if p.total_download > 0]
            if not peers:
                return None
            peer = max(peers, key=lambda p: (p.down_speed, p.total_download))
            # A dial attempt, uTP transport or a matching IP alone does not
            # prove that libtorrent established the connection via BEP 55.
            route = "Hole Punch" if peer.flags & getattr(lt.peer_info, "holepunched", 0) else "Direct"
            self.last_routes[ih] = route
            return route
        except RuntimeError:
            return None

    def resume_peers(self, infohash: str, *, stalled=False) -> None:
        key = infohash.lower()
        handle = self._handles.get(key)
        if handle is None or not (stalled or self.relay):
            return
        status = handle.status()
        if status.num_peers and not (stalled and not status.download_payload_rate):
            return
        # A first announce may have run before DHT bootstrap completed.
        # Retry just the requested torrent, coalescing concurrent range reads.
        now = time.monotonic()
        if stalled and now >= self._dht_retry_at.get(key, 0):
            try:
                handle.force_dht_announce()
                self._dht_retry_at[key] = now + 30
            except RuntimeError:
                pass  # The handle may have been removed during playback.
        if self.relay:
            self.relay.request(infohash)

    def has_torrent(self, infohash: str) -> bool:
        return str(infohash).lower() in self._handles

    def torrent_size(self, infohash: str) -> int | None:
        """Full size of the torrent payload (from metadata, not the file on disk).

        A partially downloaded sparse file can already report the full size,
        but a not-yet-allocated one reports 0; the metadata is authoritative and
        keeps HTTP Content-Length/Content-Range correct while downloading.
        """
        handle = self._handles.get(str(infohash).lower())
        if handle is None:
            return None
        try:
            torrent = handle.torrent_file()
            if torrent is None:
                return None
            return int(torrent.total_size())
        except Exception:
            return None

    def is_complete(self, infohash: str) -> bool:
        handle = self._handles.get(str(infohash).lower())
        if handle is None:
            return False
        try:
            status = handle.status()
            return bool(status.is_seeding) or float(status.progress) >= 1.0
        except Exception:
            return False

    async def wait_for_range(
        self,
        infohash: str,
        start: int,
        end: int | None,
        timeout: float = 120.0,
    ) -> bool:
        """Wait until every piece covering [start, end] has been downloaded.

        Reading an incomplete region straight from libtorrent's sparse file
        returns zeros, which the player decodes as garbage and stalls on. Since
        ``download()`` returns as soon as the first piece is ready, each range
        read must wait for its own pieces.
        """
        infohash = str(infohash).lower()
        handle = self._handles.get(infohash)
        if handle is None:
            return False
        if self.is_complete(infohash):
            return True
        try:
            torrent = handle.torrent_file()
            if torrent is None:
                return False
            piece_length = int(torrent.piece_length())
            total = int(torrent.total_size())
            num_pieces = int(torrent.num_pieces())
        except Exception:
            return False
        if total <= 0 or piece_length <= 0:
            return False
        if end is None or end >= total:
            end = total - 1
        start = max(0, start)
        if start > end:
            return True
        first = start // piece_length
        last = min(end // piece_length, num_pieces - 1)

        try:
            for piece in range(first, last + 1):
                if not handle.have_piece(piece):
                    # Let libtorrent pull the requested region first instead of
                    # waiting for sequential_download to reach it.
                    handle.set_piece_deadline(piece, 5000)
        except Exception:
            pass

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            try:
                if all(handle.have_piece(p) for p in range(first, last + 1)):
                    return True
                err = str(handle.status().error or "")
            except Exception:
                return False
            if err:
                return False
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.2)
