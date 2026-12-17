"""Optional authenticated exchange of observed addresses. No payload forwarding."""
import asyncio
import ipaddress
import os
import re
import secrets
from contextlib import suppress

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

router = APIRouter()
_sources = {}
_last_source = {}


async def _authorize(ws):
    key = os.getenv("REKI_RELAY_KEY", "")
    if (len(key) < 32 or ws.headers.get("origin") or not secrets.compare_digest(
            ws.headers.get("authorization", "").encode(), ("Bearer " + key).encode())):
        await ws.close(code=1008)
        return False
    await ws.accept()
    return True


def _public_host(ws):
    try:
        ip = ipaddress.ip_address(ws.client.host)
    except (AttributeError, ValueError):
        return ""
    return str(ip) if ip.version == 4 and ip.is_global and not ip.is_multicast else ""


@router.websocket("/relay/source")
async def source(ws: WebSocket):
    if not await _authorize(ws):
        return
    hashes = set()
    try:
        while True:
            batch = await ws.receive_json()
            if (not isinstance(batch, list) or len(batch) > 1024
                    or len(hashes) + len(batch) > 250000):
                break
            for ih in batch:
                if not isinstance(ih, str) or not re.fullmatch("[0-9a-f]{40}", ih):
                    return
                hashes.add(ih)
                _sources.setdefault(ih, set()).add(ws)
    except (WebSocketDisconnect, ValueError, KeyError):
        pass
    finally:
        for ih in hashes:
            group = _sources[ih]
            group.discard(ws)
            if not group:
                del _sources[ih]
                _last_source.pop(ih, None)
        with suppress(RuntimeError, OSError, WebSocketDisconnect):
            await ws.close()


@router.websocket("/relay/get/{ih}/{port}")
async def download(ws: WebSocket, ih: str, port: int):
    if not await _authorize(ws):
        return
    group = _sources.get(ih)
    if not group or not 1024 <= port <= 65535:
        await ws.close(code=1013)
        return
    try:
        # Never take the reverse address from a client-supplied request body.
        candidates = group - {_last_source.get(ih)}
        peer = secrets.choice(tuple(candidates or group))
        _last_source[ih] = peer
        host = _public_host(ws)
        peer_host = _public_host(peer)
        peer_port = int(peer.query_params.get("utp", "0"))
        punch = bool(host and peer_host and 1024 <= peer_port <= 65535
                     and ws.query_params.get("utp") == "1")
        # Retain the old control envelope for mixed-version clients.
        if host:
            await asyncio.wait_for(peer.send_json(dict(
                ticket=secrets.token_hex(24), ih=ih, host=host, port=port,
                punch=punch, forward=False)), 3)
        if punch:
            await ws.send_json(dict(punch=True, host=peer_host, port=peer_port))
    except (asyncio.TimeoutError, WebSocketDisconnect, OSError, RuntimeError, ValueError):
        pass
    finally:
        with suppress(RuntimeError, OSError, WebSocketDisconnect):
            await ws.close()
