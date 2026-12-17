"""Central manifest-catalog for the reki P2P mode.

A tiny standalone FastAPI service (own process). Every reki node pushes its
own manifest here and periodically pulls the merged network manifest back.

Two peer-discovery channels exist by design:

- the standard BitTorrent tracker (opentracker) handles the announce-based
  peer exchange for the actual data transfer;
- this service also returns, per track, the endpoints of the nodes that
  currently seed it (from their manifest pushes). A downloading node dials
  those directly via connect_peer() in parallel with the announce, which
  removes the tracker round-trip from the download start path. Only public
  IP addresses are ever stored or handed out (nodes must be dialable over
  the internet; LAN/local addresses are rejected here).

Run:  uvicorn tracker:app --host 0.0.0.0 --port 9000
"""

from __future__ import annotations

import ipaddress
import time
import re
from typing import Any

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field
from app.p2p.relay_tracker import router as relay_router

app = FastAPI(title="reki tracker", version="0.2")
app.include_router(relay_router)

# infohash -> manifest record. One record per infohash regardless of how many
# nodes announced it (deduplication requirement).
_tracks: dict[str, dict[str, Any]] = {}

# infohash -> {(ip, port): {"peer_id": str, "seen": float}}. The dialable
# endpoints of the nodes seeding each track (manifest pushes carry them).
_peers: dict[str, dict[tuple[str, int], dict[str, Any]]] = {}

# peer_id -> last_seen timestamp. Used ONLY to count live nodes.
_nodes: dict[str, float] = {}

# A node stays counted while it keeps re-announcing (nodes push their
# manifest every sync interval). Peer endpoints share the same TTL.
NODE_TTL_SECONDS = 600.0

# Cap on endpoints returned per track: a handful is all a leecher needs.
MAX_PEERS_PER_TRACK = 10


class ManifestIn(BaseModel):
    peer_id: str
    tracks: list[dict[str, Any]] = Field(default_factory=list)
    # Torrent listen port of the pushing node and the public address other
    # nodes should dial. Empty ip = use the request source address.
    port: int = 0
    ip: str | None = ""


def _normalize_record(rec: dict[str, Any]) -> dict[str, Any] | None:
    infohash = str(rec.get("infohash") or "").strip().lower()
    if not re.fullmatch("[0-9a-f]{40}", infohash):
        return None
    return {
        "infohash": infohash,
        "v1": str(rec.get("v1") or ""),
        "v2": str(rec.get("v2") or ""),
        "artist": str(rec.get("artist") or ""),
        "title": str(rec.get("title") or ""),
        "album": str(rec.get("album") or ""),
        "duration": float(rec.get("duration") or 0.0),
        "size": int(rec.get("size") or 0),
        "filename": str(rec.get("filename") or ""),
    }


def _public_ip(raw: str) -> str | None:
    """A dialable public IP literal, or None (LAN/loopback/bogus rejected)."""
    try:
        ip = ipaddress.ip_address(raw.strip().strip("[]"))
    except ValueError:
        return None
    if ip.version == 4 and ip.is_global:
        return str(ip)
    return None


def _endpoint(body: ManifestIn, request: Request) -> tuple[str, int] | None:
    """(ip, port) to record for the pushing node, public addresses only."""
    port = int(body.port or 0)
    if not (0 < port < 65536):
        return None
    ip = _public_ip(body.ip or "")
    if ip is None:
        client_host = (request.client.host if request.client else "") or ""
        ip = _public_ip(client_host)
    return (ip, port) if ip else None


def _prune_peers(now: float) -> None:
    stale: list[tuple[str, tuple[str, int]]] = []
    for ih, endpoints in _peers.items():
        for ep, meta in endpoints.items():
            if now - float(meta.get("seen") or 0.0) > NODE_TTL_SECONDS:
                stale.append((ih, ep))
    for ih, ep in stale:
        bucket = _peers.get(ih)
        if bucket is not None:
            bucket.pop(ep, None)
            if not bucket:
                _peers.pop(ih, None)


def _live_peers(infohash: str, now: float) -> list[list[Any]]:
    bucket = _peers.get(infohash)
    if not bucket:
        return []
    fresh = [(ep, m) for ep, m in bucket.items() if now - float(m.get("seen") or 0.0) <= NODE_TTL_SECONDS]
    fresh.sort(key=lambda item: -float(item[1].get("seen") or 0.0))
    return [[ip, port] for (ip, port), _m in fresh[:MAX_PEERS_PER_TRACK]]


@app.get("/health")
def health():
    return {"status": "ok"}


@app.post("/manifest")
def post_manifest(body: ManifestIn, request: Request):
    _nodes[body.peer_id] = time.time()
    now = time.time()
    endpoint = _endpoint(body, request)
    added = 0
    for rec in body.tracks:
        norm = _normalize_record(rec)
        if norm is None:
            continue
        if norm["infohash"] not in _tracks:
            added += 1
        _tracks[norm["infohash"]] = norm
        if endpoint is not None:
            bucket = _peers.setdefault(norm["infohash"], {})
            bucket[endpoint] = {"peer_id": body.peer_id, "seen": now}
    _prune_peers(now)
    return {"ok": True, "accepted": len(body.tracks), "new": added, "total": len(_tracks)}


@app.get("/manifest")
def get_manifest():
    """Full merged network manifest, one flat list of track records.

    Each record carries ``peers``: public (ip, port) endpoints of live
    seeding nodes, freshest first — the list a downloading node can dial
    directly without a tracker announce round-trip.
    """
    now = time.time()
    _prune_peers(now)
    out = []
    for rec in _tracks.values():
        item = dict(rec)
        peers = _live_peers(rec["infohash"], now)
        if peers:
            item["peers"] = peers
        out.append(item)
    return out


@app.get("/peers/{infohash}")
def get_peers(infohash: str):
    """Live seeder endpoints for one infohash (public addresses only)."""
    now = time.time()
    _prune_peers(now)
    return {"infohash": infohash.lower(), "peers": _live_peers(infohash.lower(), now)}


@app.get("/nodes")
def get_nodes():
    """Number of live nodes (recent manifest pushes); no addresses stored."""
    now = time.time()
    return {"count": sum(1 for seen in _nodes.values() if now - seen <= NODE_TTL_SECONDS)}
