"""Standalone libtorrent download timing probe (diagnostics).

Mirrors the production download flow of app/p2p/torrent_client.py:
magnet add + tracker announce + sequential_download + wait for the first
piece — and logs libtorrent alerts with time.perf_counter() timestamps so
the latency budget of a download start (announce / reply / peer connect /
metadata / first piece) can be measured instead of guessed.

Runs its own throwaway libtorrent session (listen port 6991 by default),
downloads the first piece of sampled network tracks into a temp dir, records
the timing, then removes the torrent and its data.

Usage:
    python diagnostics/timing_probe.py --label before --sample 10
    python diagnostics/timing_probe.py --label after --sample 10 \
        --force-reannounce --poll 0.1 --peer-connect-timeout 4
    python diagnostics/timing_probe.py --label local-peers --sample 1 \
        --connect-peer 127.0.0.1:6881 --tracker-url http://127.0.0.1:9001

Outputs (in --out dir, default diagnostics/results):
    timing_<label>_<ts>.csv    every alert event with timestamps
    summary_<label>_<ts>.json  per-download phase deltas
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import sys
import tempfile
import threading
import time
import urllib.request
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import libtorrent as lt  # noqa: E402

# ---------------------------------------------------------------------------
# defaults from the node config, so the probe talks to the same trackers

def _config_defaults() -> dict:
    try:
        from app.config import settings

        return {
            "tracker_url": settings.tracker_url,
            "bt_tracker": settings.p2p_bt_tracker,
            "cache_dir": str(settings.p2p_cache_dir),
        }
    except Exception:
        return {"tracker_url": "", "bt_tracker": "", "cache_dir": ""}


CFG = _config_defaults()

# low-value alert classes that only add noise to the timing CSV
NOISE_ALERTS = {
    "log_alert", "peer_log_alert", "portmap_log_alert", "dht_log_alert",
    "tracker_log_alert", "session_log_alert", "torrent_log_alert",
    "picker_log_alert", "peer_status_alert", "block_info_alert",
    "piece_info_alert", "session_stats_alert", "dht_stats_alert",
    "dht_reply_alert", "dht_announce_alert", "dht_bootstrap_alert",
    "portmap_error_alert", "portmap_alert", "lsd_error_alert",
    "anonymous_endpoint_alert", "i2p_alert", "socks5_alert",
    "cache_flushed_alert", "save_resume_data_alert", "save_resume_data_failed_alert",
    "torrent_delete_failed_alert", "torrent_deleted_alert", "session_error_alert",
    "listen_succeeded_alert", "listen_failed_alert", "external_ip_alert",
    "peer_unsnubbed_alert", "peer_snubbed_alert", "peer_unchoke_alert",
    "peer_choke_alert", "peer_ban_alert", "request_dropped_alert",
    "block_timeout_alert", "block_downloading_alert", "block_finished_alert",
    "file_renamed_alert", "file_rename_failed_alert", "file_error_alert",
    "torrent_resumed_alert", "torrent_paused_alert", "torrent_checked_alert",
    "performance_alert", "torrent_conflict_alert", "torrent_need_cert_alert",
}


def alert_ih(alert) -> str:
    """Best-effort infohash of a torrent_alert across binding versions."""
    try:
        v = getattr(alert, "infohash", None)
        if v:
            return str(v).lower()
    except Exception:
        pass
    try:
        v = getattr(alert, "info_hash", None)
        if v:
            if isinstance(v, (bytes, bytearray)):
                return bytes(v).hex()
            return str(v).lower()
    except Exception:
        pass
    try:
        return str(alert.handle.info_hash()).lower()
    except Exception:
        return ""


def alert_detail(alert) -> str:
    """Human-readable message plus the fields that matter for timing."""
    parts = []
    try:
        msg = str(alert.message())
    except Exception:
        msg = ""
    for attr in ("url", "num_peers", "piece_index", "port", "ip", "category"):
        try:
            v = getattr(alert, attr, None)
        except Exception:
            v = None
        if v is None or attr == "category":
            continue
        parts.append(f"{attr}={v}")
    return " | ".join([p for p in parts if p] + ([msg] if msg else []))


class Probe:
    def __init__(self, args):
        self.args = args
        self.out_dir = Path(args.out)
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self.stamp = time.strftime("%Y%m%d_%H%M%S")
        self.label = args.label
        self.csv_path = self.out_dir / f"timing_{self.label}_{self.stamp}.csv"
        self.summary_path = self.out_dir / f"summary_{self.label}_{self.stamp}.json"
        self._csv_lock = threading.Lock()
        self._csv_file = open(self.csv_path, "w", newline="", encoding="utf-8")
        self._csv = csv.writer(self._csv_file)
        self._csv.writerow(["t_perf", "t_wall", "label", "infohash", "event", "detail"])
        self.t0 = time.perf_counter()
        self.events: list[tuple[float, str, str, str]] = []
        self._reply_peers: dict[str, list[int]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._pump: threading.Thread | None = None

        self.session = self._make_session()
        self.save_dir = Path(tempfile.mkdtemp(prefix="reki_timing_"))

    # -- session ---------------------------------------------------------

    def _make_session(self):
        iface = self._resolve_outgoing_interfaces()
        listen = f"0.0.0.0:{self.args.port}"
        if self.args.listen_interface:
            listen = f"{self.args.listen_interface}:{self.args.port}"
        elif iface and self.args.auto_interface:
            # mirror production experiment: bind listen to the uplink too
            if self.args.listen_on_uplink:
                listen = f"{iface}:{self.args.port}"
        settings = {
            "listen_interfaces": listen,
            "enable_dht": True,
            "enable_lsd": True,
            "enable_upnp": True,
            "enable_natpmp": True,
            "user_agent": "reki-timing-probe/0.1",
        }
        if self.args.peer_connect_timeout:
            settings["peer_connect_timeout"] = self.args.peer_connect_timeout
        if self.args.no_outgoing_utp:
            settings["enable_outgoing_utp"] = False
        for kv in self.args.setting or []:
            key, _, value = kv.partition("=")
            key = key.strip()
            if not key:
                continue
            v = value.strip()
            if v.lower() in ("true", "false"):
                settings[key] = v.lower() == "true"
            else:
                try:
                    settings[key] = int(v)
                except ValueError:
                    settings[key] = v
            print(f"setting {key} = {settings[key]!r}")
        if iface:
            settings["outgoing_interfaces"] = iface
            print(f"outgoing_interfaces = {iface}")
        print(f"listen_interfaces = {listen}")
        session = lt.session(settings)
        session.set_alert_mask(lt.alert.category_t.all_categories)
        return session

    @staticmethod
    def _default_route_ip(host: str) -> str:
        """Local IP the OS routes to ``host`` via a UDP connect (no packets)."""
        import socket

        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((host, 6969))
            return s.getsockname()[0]
        except Exception:
            return ""
        finally:
            s.close()

    def _resolve_outgoing_interfaces(self) -> str:
        raw = (self.args.outgoing_interface or "").strip()
        if raw:
            return raw
        if not self.args.auto_interface:
            return ""
        host = urllib.parse.urlparse(self.args.bt_tracker or CFG["bt_tracker"]).hostname
        if not host:
            return ""
        # Mirror the production detection order: route-table first (the real
        # uplink), then a UDP connect (kernel route lookup).
        try:
            from app.p2p.torrent_client import TorrentClient

            for detector in (TorrentClient._default_route_interface,):
                try:
                    ip = detector(host)
                except Exception:
                    ip = ""
                if ip:
                    return ip
        except Exception:
            pass
        try:
            ip = self._default_route_ip(host)
            return ip if ip and ip != "0.0.0.0" else ""
        except Exception:
            return ""

    def start_pump(self):
        self._pump = threading.Thread(target=self._pump_alerts, daemon=True, name="lt-alerts")
        self._pump.start()

    def _pump_alerts(self):
        while not self._stop.is_set():
            try:
                self.session.wait_for_alert(50)  # int milliseconds
                for a in self.session.pop_alerts():
                    self._on_alert(a)
            except Exception:
                self._stop.wait(0.05)

    def _on_alert(self, alert):
        name = type(alert).__name__
        if name in NOISE_ALERTS:
            return
        ih = alert_ih(alert)
        detail = alert_detail(alert)
        self.log_event(ih, name, detail)
        if name == "tracker_reply_alert":
            try:
                n = int(getattr(alert, "num_peers", 0) or 0)
            except Exception:
                n = 0
            with self._lock:
                self._reply_peers.setdefault(ih, []).append(n)

    def log_event(self, ih: str, event: str, detail: str = ""):
        t = time.perf_counter()
        wall = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        with self._csv_lock:
            self._csv.writerow([f"{t:.4f}", wall, self.label, ih, event, detail])
            self._csv_file.flush()
        with self._lock:
            self.events.append((t, ih, event, detail))

    # -- event lookups -----------------------------------------------------

    def _events_for(self, ih: str, name: str) -> list[tuple[float, str, str, str]]:
        with self._lock:
            return [e for e in self.events if e[1] == ih and e[2] == name]

    def _first(self, ih: str, name: str):
        evs = self._events_for(ih, name)
        return evs[0] if evs else None

    # -- sampling ------------------------------------------------------------

    def pick_infohashes(self, n: int) -> list[str]:
        exclude = set()
        # explicit list wins over sampling
        if self.args.infohash:
            ih_list = [i.strip().lower() for i in self.args.infohash if i.strip()]
            return ih_list[:n] if n else ih_list
        # own seeds (local library torrents)
        torrents_dir = PROJECT_ROOT / "data" / "p2p_torrents"
        if torrents_dir.is_dir():
            for p in torrents_dir.glob("*.torrent"):
                exclude.add(p.stem.lower())
        # downloaded cache
        cache_idx = Path(CFG.get("cache_dir") or PROJECT_ROOT / "data" / "p2p_cache") / "index.json"
        try:
            data = json.loads(cache_idx.read_text("utf-8"))
            if isinstance(data, dict):
                exclude.update(k.lower() for k in data)
        except Exception:
            pass
        # network manifest
        manifest = json.loads(
            urllib.request.urlopen(CFG["tracker_url"].rstrip("/") + "/manifest", timeout=30).read()
        )
        candidates = []
        for rec in manifest:
            ih = str(rec.get("infohash") or "").lower()
            if ih and ih not in exclude:
                candidates.append((ih, rec.get("artist") or "", rec.get("title") or "", rec.get("size") or 0))
        random.seed(self.args.seed if self.args.seed else None)
        sample = random.sample(candidates, min(n, len(candidates)))
        print(f"manifest={len(manifest)} candidates={len(candidates)} sampled={len(sample)}")
        for ih, artist, title, size in sample:
            print(f"  {ih[:12]}  {size/1e6:7.2f} MB  {artist} - {title}")
        return [s[0] for s in sample]

    # -- download of one torrent ---------------------------------------------

    def add_torrent(self, ih: str):
        """Add a torrent the way production does (or per probe overrides)."""
        save_path = str(self.save_dir / ih)
        os.makedirs(save_path, exist_ok=True)
        trackers = [self.args.bt_tracker or CFG["bt_tracker"]]

        ti = None
        if self.args.metainfo_dir:
            p = Path(self.args.metainfo_dir) / f"{ih}.torrent"
            if p.is_file():
                try:
                    ti = lt.torrent_info(str(p))
                except Exception:
                    ti = None

        self.log_event(ih, "DOWNLOAD_REQUESTED", f"save_path={save_path}")
        t_add = time.perf_counter()
        with_error = ""
        handle = None
        try:
            if ti is not None:
                handle = self.session.add_torrent(
                    {"ti": ti, "save_path": save_path, "trackers": trackers}
                )
            else:
                magnet = f"magnet:?xt=urn:btih:{ih}"
                for tr in trackers:
                    if tr:
                        magnet += "&tr=" + tr
                atp = lt.parse_magnet_uri(magnet)
                atp.save_path = save_path
                handle = self.session.add_torrent(atp)
        except Exception as exc:
            with_error = f"{type(exc).__name__}: {exc}"
            self.log_event(ih, "ADD_FAILED", with_error)
            return None, t_add

        try:
            handle.set_flags(lt.torrent_flags.sequential_download)
        except Exception:
            pass
        if self.args.force_reannounce:
            try:
                handle.force_reannounce()
            except Exception:
                pass
        if self.args.connect_peer:
            for ep in self.args.connect_peer:
                for one in str(ep).split(","):
                    one = one.strip()
                    if not one:
                        continue
                    try:
                        host, port = one.rsplit(":", 1)
                        handle.connect_peer((host, int(port)))
                    except Exception as exc:
                        self.log_event(ih, "CONNECT_PEER_FAILED", f"{one}: {exc}")
        self.log_event(ih, "ADD_RETURNED", "")
        return handle, t_add

    def wait_first_piece(self, ih: str, handle) -> tuple[bool, float]:
        """Poll until the first piece is available (mirrors production)."""
        deadline = time.monotonic() + self.args.timeout
        while time.monotonic() < deadline:
            try:
                if handle.have_piece(0):
                    return True, time.perf_counter()
                err = str(handle.status().error or "")
                if err:
                    self.log_event(ih, "TORRENT_ERROR", err)
                    return False, time.perf_counter()
            except Exception:
                return False, time.perf_counter()
            time.sleep(self.args.poll)
        return False, time.perf_counter()

    def remove(self, handle):
        try:
            handle.remove_torrent(lt.options_t.delete_files)
        except Exception:
            try:
                handle.remove_torrent()
            except Exception:
                pass

    # -- phases -----------------------------------------------------------------

    def phases_for(self, ih: str, t_add: float, t_first_piece: float | None):
        ev_add = self._first(ih, "DOWNLOAD_REQUESTED")
        ev_announce = self._first(ih, "tracker_announce_alert")
        ev_reply = self._first(ih, "tracker_reply_alert")
        ev_connect = self._first(ih, "peer_connect_alert")
        ev_incoming = self._first(ih, "incoming_connection_alert")
        ev_meta = self._first(ih, "metadata_received_alert")
        ev_piece = self._first(ih, "piece_finished_alert")
        ev_added = self._first(ih, "torrent_added_alert") or self._first(ih, "add_torrent_alert")

        def delta(a, b):
            if a is None or b is None:
                return None
            return round(b[0] - a[0], 4)

        return {
            "t_add_call": round(t_add - self.t0, 4),
            "d_add_to_added_alert": delta(ev_add, ev_added),
            "d_add_to_announce_sent": delta(ev_add, ev_announce),
            "d_announce_sent_to_reply": delta(ev_announce, ev_reply),
            "d_reply_to_first_peer_connect": delta(ev_reply, ev_connect),
            "d_reply_to_first_incoming": delta(ev_reply, ev_incoming),
            "d_peer_connect_to_metadata": delta(ev_connect, ev_meta),
            "d_metadata_to_first_piece": delta(ev_meta, ev_piece),
            "d_add_to_first_piece": delta(ev_add, ev_piece),
            "t_wait_loop_return": round(t_first_piece - self.t0, 4)
            if t_first_piece
            else None,
            "first_piece": t_first_piece is not None,
            "announce_count_before_reply": len(
                [e for e in self._events_for(ih, "tracker_announce_alert") if ev_reply is None or e[0] <= ev_reply[0]]
            ),
            "reply_peers": list(self._reply_peers.get(ih, [])),
            "peer_connects": len(self._events_for(ih, "peer_connect_alert")),
            "peer_disconnects": len(self._events_for(ih, "peer_disconnected_alert")),
        }

    # -- run modes --------------------------------------------------------------

    def run(self):
        infohashes = self.pick_infohashes(self.args.sample)
        self.start_pump()
        time.sleep(0.2)  # let the pump settle

        results = []
        if self.args.parallel > 1:
            results = self._run_parallel(infohashes)
        else:
            for ih in infohashes:
                results.append(self._run_one(ih))

        summary = {
            "label": self.label,
            "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "sampled": infohashes,
            "outgoing_interfaces_resolved": self._resolve_outgoing_interfaces(),
            "args": {
                k: getattr(self.args, k)
                for k in (
                    "sample", "timeout", "poll", "port", "bt_tracker",
                    "force_reannounce", "peer_connect_timeout", "connect_peer",
                    "metainfo_dir", "parallel", "tracker_url",
                    "outgoing_interface", "auto_interface",
                    "listen_interface", "listen_on_uplink", "no_outgoing_utp",
                )
            },
            "downloads": results,
        }
        self.summary_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\ncsv:    {self.csv_path}")
        print(f"summary:{self.summary_path}")

        self._stop.set()
        try:
            self.session.pause()
        except Exception:
            pass
        self._csv_file.close()

    def _run_one(self, ih: str) -> dict:
        print(f"--- downloading {ih[:12]} ...", flush=True)
        handle, t_add = self.add_torrent(ih)
        ok, t_first = (False, None) if handle is None else self.wait_first_piece(ih, handle)
        if handle is not None:
            ev = self._first(ih, "piece_finished_alert")
            if ev and ok:
                t_first = ev[0]  # alert time beats the polling loop
            self.remove(handle)
        phases = self.phases_for(ih, t_add, t_first if ok else None)
        total = phases.get("d_add_to_first_piece")
        print(f"    first piece: {'YES' if ok else 'NO'}"
              f"  add->piece={total if total is not None else 'n/a'}s"
              f"  announce_sent={phases['d_add_to_announce_sent']}"
              f"  reply={phases['d_announce_sent_to_reply']}"
              f"  connect={phases['d_reply_to_first_peer_connect']}"
              f"  metadata={phases['d_peer_connect_to_metadata']}"
              f"  data={phases['d_metadata_to_first_piece']}")
        return {"infohash": ih, "first_piece": ok, **phases}

    def _run_parallel(self, infohashes: list[str]) -> list[dict]:
        print(f"=== adding {len(infohashes)} torrents in parallel ===", flush=True)
        added = []
        for ih in infohashes:
            handle, t_add = self.add_torrent(ih)
            added.append((ih, handle, t_add))
        pending = [(ih, h, t) for ih, h, t in added if h is not None]
        results = []
        deadline = time.monotonic() + self.args.timeout
        while pending and time.monotonic() < deadline:
            still = []
            for ih, handle, t_add in pending:
                try:
                    if handle.have_piece(0):
                        ev = self._first(ih, "piece_finished_alert")
                        t_first = ev[0] if ev else time.perf_counter()
                        self.remove(handle)
                        phases = self.phases_for(ih, t_add, t_first)
                        results.append({"infohash": ih, "first_piece": True, **phases})
                        print(f"    {ih[:12]} first piece at {phases['d_add_to_first_piece']}s", flush=True)
                        continue
                except Exception:
                    pass
                still.append((ih, handle, t_add))
            pending = still
            time.sleep(0.1)
        for ih, handle, t_add in pending:
            self.remove(handle)
            results.append({"infohash": ih, "first_piece": False, **self.phases_for(ih, t_add, None)})
        return results


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--label", default="run")
    ap.add_argument("--sample", type=int, default=10)
    ap.add_argument("--seed", type=int, default=None)
    ap.add_argument("--timeout", type=float, default=45.0)
    ap.add_argument("--poll", type=float, default=0.5)
    ap.add_argument("--port", type=int, default=6991)
    ap.add_argument("--bt-tracker", default=CFG["bt_tracker"])
    ap.add_argument("--tracker-url", default=CFG["tracker_url"])
    ap.add_argument("--parallel", type=int, default=1)
    ap.add_argument("--force-reannounce", action="store_true")
    ap.add_argument("--peer-connect-timeout", type=int, default=None)
    ap.add_argument("--outgoing-interface", default="",
                    help="explicit local IP(s) for settings_pack::outgoing_interfaces")
    ap.add_argument("--auto-interface", action="store_true",
                    help="auto-detect the default-route interface for the bt tracker")
    ap.add_argument("--listen-interface", default="",
                    help="explicit local IP for listen_interfaces (overrides 0.0.0.0)")
    ap.add_argument("--listen-on-uplink", action="store_true",
                    help="with --auto-interface: bind listen_interfaces to the uplink IP")
    ap.add_argument("--no-outgoing-utp", action="store_true",
                    help="disable outgoing uTP connections (TCP-first dialing)")
    ap.add_argument("--infohash", action="append", default=None,
                    help="download this infohash instead of sampling (repeatable)")
    ap.add_argument("--setting", action="append", default=None, metavar="KEY=VALUE",
                    help="extra libtorrent session setting (repeatable)")
    ap.add_argument("--connect-peer", action="append", default=None,
                    help="ip:port to connect_peer() right after add (repeatable)")
    ap.add_argument("--metainfo-dir", default=None,
                    help="add torrents via .torrent files from this dir instead of magnets")
    ap.add_argument("--out", default=str(PROJECT_ROOT / "diagnostics" / "results"))
    args = ap.parse_args()

    probe = Probe(args)
    probe.run()


if __name__ == "__main__":
    main()
