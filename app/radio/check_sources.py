"""Short-lived stat-only helper. An unavailable Windows share can block os.stat."""

import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor


def attributes(path):
    try:
        info = os.stat(path)
        return info.st_size, info.st_mtime_ns
    except OSError:
        return None


if __name__ == "__main__":
    paths = json.load(sys.stdin)
    with ThreadPoolExecutor(max_workers=4) as pool:
        json.dump(list(pool.map(attributes, paths)), sys.stdout)
