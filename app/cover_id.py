import re


def valid_cover(value):
    """SHA-1 of the single torrent piece and its bounded byte length."""
    if isinstance(value, str) and re.fullmatch(r"[a-f0-9]{40}:[1-9][0-9]{0,4}", value):
        if int(value[41:]) <= 65536:
            return value
    return None
