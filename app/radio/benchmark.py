"""Explicit decoder-only SMB benchmark, bounded to ten selected local tracks."""
import time
from app.config import settings
from .store import catalog, process_lock, status, Conflict


def benchmark(ids, windows, cfg=settings):
    from .audio import extracts, ReadError, Unusable, MAX_FULL
    if not ids or len(ids)>10 or len(set(ids))!=len(ids):
        raise ValueError("Select 1–10 distinct local track IDs")
    rows = {r["id"]:r for r in catalog(cfg)}
    if not set(ids).issubset(rows):
        raise ValueError("Unknown local track ID")
    results = []
    with process_lock(cfg.data_dir):
        job = status(data=cfg.data_dir)
        if job and job["state"] in ("queued","running"):
            raise Conflict("Radio job is active")
        for i, tid in enumerate(ids):
            row = rows[tid]
            record = {"id":tid}
            if not row["duration"] or row["duration"]>MAX_FULL:
                record["error"] = "Known duration of at most 15 minutes required"
                results.append(record)
                continue
            # Alternate order to reduce systematic warm filesystem cache bias.
            order = ("auto","seek") if i%2==0 else ("seek","auto")
            for strategy in order:
                started = time.monotonic()
                try:
                    clips, center = extracts(row,windows,["clap","acoustic"],lambda:False,strategy)
                    record[strategy] = {"seconds":round(time.monotonic()-started,3),
                                        "windows":len(clips),"samples":sum(len(a) for _,a in clips)+len(center)}
                except (ReadError,Unusable):
                    record[strategy] = {"error":"Audio source unavailable or invalid"}
            results.append(record)
    return {"results":results,"note":"Decoder only; alternating order, SMB/OS cache may affect results"}
