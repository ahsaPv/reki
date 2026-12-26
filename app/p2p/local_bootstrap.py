"""Learn public IPv4 routes from a co-located BitTorrent client during a cold start."""
import asyncio
import ipaddress
import os
import re
import socket
import time

import libtorrent as lt

from .dht import contacts

GROUP = "239.192.152.143"


def sibling_port(packet, source, interface, own_port):
    # Never use an address from the payload or accept another LAN host.
    if source != interface or not packet.startswith(b"BT-SEARCH * HTTP/1.1\r\n"):
        return None
    match = re.search(rb"(?im)^Port:[ \t]*(\d{1,5})\r?$", packet)
    if match:
        port = int(match[1])
        if 1024 <= port <= 65535 and port != own_port:
            return port
    return None


def referrals(packet, tx):
    try:
        msg = lt.bdecode(packet)
        if msg.get(b"t") != tx or msg.get(b"y") != b"r":
            return []
        nodes = msg[b"r"][b"nodes"]
        if not isinstance(nodes, bytes) or len(nodes) % 26:
            return []
        compact = [nodes[i+20:i+26] for i in range(0, min(len(nodes), 8*26), 26)]
        return [(str(ipaddress.IPv4Address(v[:4])), int.from_bytes(v[4:], "big"))
                for v in contacts({b"nodes": compact}).get(b"nodes", [])]
    except (ValueError, KeyError, TypeError, RuntimeError, AttributeError):
        return []


async def bootstrap_local(session, bootstrap, interface, stats):
    """Only ask for routing contacts. No search terms, library IDs or peer requests."""
    await asyncio.sleep(15)
    if not interface or bootstrap.counts[0] >= 8:
        return
    loop = asyncio.get_running_loop()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("", 6771))
            membership = socket.inet_aton(GROUP) + socket.inet_aton(interface)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, membership)
            sock.setblocking(False)
            deadline = time.monotonic() + 60
            while bootstrap.counts[0] < 8:
                left = deadline - time.monotonic()
                if left <= 0:
                    return
                packet, addr = await asyncio.wait_for(loop.sock_recvfrom(sock, 1024), left)
                port = sibling_port(packet, addr[0], interface, session.listen_port())
                if port:
                    break
            else:
                return
        seen = set()
        node_id = os.urandom(20)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            await loop.sock_connect(sock, (interface, port))
            for _ in range(12):
                if bootstrap.counts[0] >= 32 or len(seen) >= 64:
                    break
                tx = os.urandom(4)
                query = {b"t": tx, b"y": b"q", b"q": b"find_node",
                         b"a": {b"id": node_id, b"target": os.urandom(20)}}
                await loop.sock_sendall(sock, lt.bencode(query))
                try:
                    reply = await asyncio.wait_for(loop.sock_recv(sock, 1500), 2)
                except asyncio.TimeoutError:
                    continue
                for host, number in referrals(reply, tx):
                    if host not in seen and host not in bootstrap.external:
                        seen.add(host)
                        session.add_dht_node((host, number))
                stats["local_routes"] = len(seen)
                await asyncio.sleep(1)
    except (OSError, asyncio.TimeoutError, RuntimeError):
        # Multicast or simultaneous listeners may be unavailable.
        return
