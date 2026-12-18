"""Choose an ephemeral port shared by BitTorrent TCP and uTP."""
import os
import secrets
import socket


def automatic_port(interface):
    if os.name != "nt":
        return 0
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
