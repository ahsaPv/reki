"""On-disk timing log for torrent download starts (libtorrent alerts).

Enabled via ``config.ini`` ``[p2p] timing_log = 1`` (or REKI_P2P_TIMING_LOG).
``TorrentClient``'s alert pump feeds every alert here; only events relevant
to download-start latency are kept and written to a CSV under the node's
data dir (one file per process run). The first ``piece_finished_alert`` per
infohash also emits a computed ``DOWNLOAD_SUMMARY`` row: seconds from the
``download()`` call to the first real byte of data.
"""

from __future__ import annotations

import csv
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Alert classes relevant to start latency; everything else is dropped.
TRACKED_ALERTS = frozenset(
    {
        "torrent_added_alert",
        "add_torrent_alert",
        "tracker_announce_alert",
        "tracker_reply_alert",
        "tracker_error_alert",
        "tracker_warning_alert",
        "peer_connect_alert",
        "incoming_connection_alert",
        "peer_disconnected_alert",
        "metadata_received_alert",
        "state_changed_alert",
        "piece_finished_alert",
        "torrent_finished_alert",
    }
)


def alert_infohash(alert) -> str:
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


def alert_message(alert) -> str:
    try:
        return str(alert.message())
    except Exception:
        return ""


class TimingProbe:
    """Thread-safe CSV writer of libtorrent download-start events."""

    def __init__(self, log_dir: str | Path):
        self._dir = Path(log_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        self.path = self._dir / f"timing_{stamp}.csv"
        self._t0 = time.perf_counter()
        self._lock = threading.Lock()
        self._file = open(self.path, "w", newline="", encoding="utf-8")
        self._csv = csv.writer(self._file)
        self._csv.writerow(["t_perf", "t_wall", "infohash", "event", "detail"])
        self._request: dict[str, float] = {}
        self._closed = False

    # -- public ---------------------------------------------------------------

    def mark_request(self, infohash: str) -> None:
        """Timestamp the download() call for an infohash."""
        infohash = infohash.lower()
        with self._lock:
            self._request.setdefault(infohash, time.perf_counter())

    def on_alert(self, alert) -> None:
        name = type(alert).__name__
        if name not in TRACKED_ALERTS:
            return
        ih = alert_infohash(alert)
        t = time.perf_counter()
        detail = alert_message(alert)
        extra = getattr(alert, "num_peers", None)
        if name == "tracker_reply_alert" and extra is not None:
            detail += f" num_peers={extra}"
        with self._lock:
            if self._closed:
                return
            try:
                self._csv.writerow(
                    [
                        f"{t - self._t0:.4f}",
                        datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                        ih,
                        name,
                        detail,
                    ]
                )
                if name == "piece_finished_alert" and ih in self._request:
                    delta = t - self._request.pop(ih)
                    self._csv.writerow(
                        [
                            f"{delta:.4f}",
                            datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                            ih,
                            "DOWNLOAD_SUMMARY",
                            f"download_call_to_first_piece={delta:.4f}s",
                        ]
                    )
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            try:
                self._file.flush()
                self._file.close()
            except Exception:
                pass
