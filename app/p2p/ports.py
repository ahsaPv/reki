"""Choose an ephemeral port shared by BitTorrent TCP and uTP."""
import os
import secrets
import socket


def automatic_port(interface, *, dual_stack=False):
    if os.name != "nt" and not dual_stack:
        return 0
    # With ":0" libtorrent allocates different ports for v4 and v6, but
    # session.dht_announce advertises a single port for both families.
    # Windows can reserve different ranges for UDP and TCP. libtorrent
    # normally picks TCP first and may end up with a failed uTP bind.
    for _ in range(32):
        with socket.socket(type=socket.SOCK_DGRAM) as udp, socket.socket() as tcp:
            port = 20000 + secrets.randbelow(29152)
            try:
                udp.bind((interface, port))
                tcp.bind((interface, port))
            except OSError:
                continue
            return port
    raise OSError("No available port for both TCP and uTP")
