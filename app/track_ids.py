"""Local IDs are integers. Network IDs must survive SQLite numeric affinity."""
import re


def parse_id(value):
    if type(value) not in (int, str):
        raise ValueError("Invalid track ID")
    raw = str(value).strip()
    if re.fullmatch(r"[a-fA-F0-9]{40}", raw):
        return raw.lower()
    if re.fullmatch(r"[0-9]{1,19}", raw) and int(raw) <= 2**63 - 1:
        return int(raw)
    raise ValueError("Invalid track ID")


def store_id(value):
    tid = parse_id(value)
    return tid if isinstance(tid, int) else "p2p:" + tid


def restore_id(value):
    if isinstance(value, str) and value.startswith("p2p:"):
        value = value[4:]
    return parse_id(value)
