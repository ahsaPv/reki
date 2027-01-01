"""Bounded subprocess decoding, with no audio writes to the catalogue."""
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np

RATE = 48000
SAMPLES = RATE * 10
MAX_FULL = 900


class Cancelled(Exception):
    pass


class ReadError(Exception):
    pass


class Unusable(Exception):
    pass


def starts(duration, count):
    if count not in (3, 5, 7) or not math.isfinite(duration) or duration <= 0:
        raise ValueError("Invalid duration or window count")
    return sorted(set(round(max(0, min(duration - 10, duration * (0.15 + 0.7 * i / (count-1)) - 5)), 6)
                      for i in range(count)))


def run(args, cancelled=lambda: False, timeout=60):
    try:
        proc = subprocess.Popen(args, shell=False, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except OSError as exc:
        raise ReadError("Required executable unavailable or cannot start") from exc
    end = time.monotonic() + timeout
    try:
        while True:
            if cancelled():
                raise Cancelled()
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise ReadError("Audio source operation timed out")
            try:
                out, _ = proc.communicate(timeout=min(0.5, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if proc.returncode:
            raise ReadError("Audio source operation failed")
        return out
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()


def stat_source(path, cancelled=lambda: False):
    # A Windows SMB stat may block indefinitely; isolate it in a killable process.
    code = "import os,sys,json; s=os.stat(sys.argv[1]); print(json.dumps([s.st_size,s.st_mtime_ns]))"
    return json.loads(run([sys.executable, "-c", code, path], cancelled, 15))


def duration_of(path, duration, cancelled):
    try:
        d = float(duration)
        if math.isfinite(d) and d > 0:
            return d
    except (TypeError, ValueError):
        pass
    raw = run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
               "-of", "json", "-i", path], cancelled, 30)
    try:
        d = float(json.loads(raw)["format"]["duration"])
        if math.isfinite(d) and d > 0:
            return d
    except (ValueError, KeyError, TypeError):
        pass
    raise Unusable("No valid duration")


def decode(path, offset, length, cancelled):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "2",
           "-ss", str(offset), "-i", path, "-t", str(length), "-map", "0:a:0",
           "-vn", "-ac", "1", "-ar", str(RATE), "-f", "f32le", "pipe:1"]
    raw = run(cmd, cancelled, 120)
    if len(raw) % 4:
        raise ReadError("Invalid PCM byte count")
    return np.frombuffer(raw, dtype="<f4")


def valid(audio):
    return bool(len(audio) and np.isfinite(audio).all() and
                np.sqrt(np.mean(np.square(audio, dtype=np.float64))) > 1e-5)


def model_window(audio):
    if not valid(audio):
        raise Unusable("Silent or invalid audio")
    return np.resize(audio[:SAMPLES], SAMPLES).astype(np.float32)


def extracts(row, count, groups, cancelled, strategy='auto'):
    path = row["path"]
    if not Path(path).is_absolute():
        # Legacy relative catalog paths are local paths, not FFmpeg input URLs.
        path = os.path.abspath(path)
    duration = duration_of(path, row["duration"], cancelled)
    positions = starts(duration, count)
    center = max(0, (duration-60)/2)
    length = min(60, duration)
    if strategy != "seek" and duration <= MAX_FULL:
        # Cap even if the catalogue duration is wrong; avoid unrestricted RAM use.
        audio = decode(path, 0, MAX_FULL, cancelled)
        duration = len(audio)/RATE
        if duration >= MAX_FULL:
            actual = duration_of(path,0,cancelled)
            if actual > MAX_FULL:
                return extracts(dict(row,duration=actual),count,groups,cancelled,"seek")
        if not duration:
            raise Unusable("No audio")
        positions = starts(duration, count)
        center = max(0, (duration-60)/2)
        length = min(60, duration)
        def segment(a, b):
            return audio[round(a*RATE):round((a+b)*RATE)]
    else:
        def segment(a, b):
            return decode(path, a, b, cancelled)
    windows = [(p, segment(p, 10)) for p in positions] if set(groups)-{"acoustic"} else []
    central = segment(center, length) if "acoustic" in groups else None
    return windows, central
