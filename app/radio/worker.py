"""Isolated worker. Models are loaded once, never by HTTP."""
import threading
import time

from app.config import settings
from .store import (catalog, connect, select_sample, source_key, observe, has, failed,
                    save, record_failure, process_lock, update_job, status, Conflict)
from .weights import describe
from .audio import stat_source, extracts, Cancelled, ReadError, Unusable
from .features import Clap, Style, Mood, acoustic


def execute(jid, cfg=settings, adapters=None, decoder=extracts, stat=stat_source):
    with process_lock(cfg.data_dir):
        job = status(jid,cfg.data_dir)
        if not job or job["state"]!="queued":
            return
        spec = job["spec"]
        groups, windows = spec["groups"], spec["windows"]
        p = {"stage":"loading","device":"cpu","total":0,"processed":0,"succeeded":0,
             "cached":0,"partial":0,"failed":0,"groups":{g:{"succeeded":0,"cached":0,"failed":0} for g in groups},
             "errors":[],"elapsed":0,"rate":0,"eta":None}
        if not update_job(jid,p,data=cfg.data_dir):
            return
        stop, done = threading.Event(), threading.Event()
        if job["cancel"]:
            stop.set()
        begin = time.monotonic()
        new_seconds = 0.
        new_tracks = 0
        def monitor():
            while not done.is_set():
                try:
                    with connect(cfg.data_dir) as db:
                        row = db.execute("SELECT state,cancel FROM jobs WHERE id=?",(jid,)).fetchone()
                        if not row or row["state"]!="running":
                            stop.set()
                            return
                        if row["cancel"]:
                            stop.set()
                        db.execute("UPDATE jobs SET heartbeat=? WHERE id=? AND state='running'",(time.time(),jid))
                except Exception:
                    stop.set()
                    return
                done.wait(1)
        thread = threading.Thread(target=monitor,daemon=True)
        thread.start()
        state = "completed"
        def report():
            p["elapsed"] = round(time.monotonic()-begin,3)
            p["rate"] = round(new_tracks/new_seconds,4) if new_seconds and new_tracks else 0
            remaining = max(0,p["total"]-p["processed"])
            p["eta"] = round(remaining/p["rate"],1) if p["rate"] else None
            if spec["mode"]=="sample":
                reliable = new_tracks>=10 and p["failed"]==0 and p["partial"]==0 and p["rate"]>0
                p["estimate_reliable"] = reliable
                p["estimate_20000_seconds"] = round(20000/p["rate"]) if p["rate"] else None
                p["estimate_remaining_seconds"] = round(max(0,p.get("remaining_library",p.get("library_total",0))-new_tracks)/p["rate"]) if p["rate"] else None
            update_job(jid,p,data=cfg.data_dir)
        def note(kind):
            if kind not in p["errors"]:
                p["errors"].append(kind)
        try:
            rows = catalog(cfg)
            p["library_total"] = len(rows)
            if spec["mode"]=="sample":
                included = set(spec.get("include_ids", []))
                forced = [r for r in rows if r["id"] in included]
                rows = forced + select_sample([r for r in rows if r["id"] not in included],
                                              spec["count"]-len(forced),spec["seed"],spec.get("ids"))
            p["total"] = len(rows)
            versions, models, model_errors = {}, {}, {}
            directory = cfg.data_dir/"radio_models"
            for g in groups:
                if stop.is_set():
                    raise Cancelled()
                info = describe(g,windows,directory,verify=adapters is None)
                versions[g] = info["version"]
                try:
                    if adapters is not None:
                        models[g] = adapters[g]
                    elif not info["ready"]:
                        raise RuntimeError("Missing dependencies or weights")
                    elif g=="clap":
                        obj = Clap(spec["device"],directory,stop.is_set)
                        models[g] = obj.extract
                        p["device"] = obj.device
                        if obj.warning:
                            note(obj.warning)
                    elif g=="style":
                        models[g] = Style(directory,stop.is_set).extract
                    elif g=="mood":
                        models[g] = Mood(directory,stop.is_set).extract
                    else:
                        models[g] = acoustic
                except Exception:
                    model_errors[g] = ("CUDA CLAP inference failed; check PyTorch GPU architecture and VRAM"
                                       if g=="clap" and spec["device"]=="cuda" and info["ready"] else
                                       "Model unavailable; run python -m app.radio prepare --groups "+g)
                    if g=="clap" and spec["device"]!="cuda":
                        model_errors[g] += "; ensure the CLAP bootstrap cache is prepared"
                    note(model_errors[g])
            with connect(cfg.data_dir) as db:
                for g in groups:
                    if g in model_errors:
                        db.execute("INSERT OR REPLACE INTO model_errors VALUES (?,?,?,?)",(g,versions[g],model_errors[g],time.time()))
                        p['groups'][g]['last_error'] = model_errors[g]
                    else:
                        db.execute("DELETE FROM model_errors WHERE group_name=? AND version=?",(g,versions[g]))
            p["versions"] = versions
            # Estimate remaining using the last verified snapshot (not live SMB scans).
            from .jobs import coverage
            snapshot = coverage(windows,cfg,groups)
            p["remaining_library"] = snapshot["total"]-snapshot["complete_count"]
            p["warmup_seconds"] = round(time.monotonic()-begin,3)
            p["stage"] = "analysis"
            report()
            if not models:
                state = "failed"
                return
            consecutive = 0
            # One track at a time; no unbounded prefetch, at most two decoder threads.
            for row in rows:
                if stop.is_set():
                    raise Cancelled()
                tid = row["id"]
                started = time.monotonic()
                fp = None
                todo, good, bad, cached = [],0,0,0
                try:
                    size, mtime = stat(row["path"],stop.is_set)
                    fp = source_key(row["path"],size,mtime)
                    with connect(cfg.data_dir) as db:
                        observe(db,row,fp)
                        for g in groups:
                            exists = has(db,tid,g,versions[g],fp)
                            retry = failed(db,tid,g,versions[g],fp) or failed(db,tid,g,versions[g],"")
                            already = db.execute("SELECT 1 FROM job_success WHERE job_id=? AND track_id=? AND group_name=? AND version=? AND fingerprint=?", (jid,tid,g,versions[g],fp)).fetchone()
                            if not already and (spec["mode"]=="rebuild" or (spec["mode"]=="retry_failed" and retry) or (
                                    spec["mode"]!="retry_failed" and not exists)):
                                todo.append(g)
                            elif exists:
                                good += 1
                                cached += 1
                                p["groups"][g]["cached"] += 1
                    active = [g for g in todo if g in models]
                    if active:
                        w, center = decoder(row,windows,active,stop.is_set)
                        # Verify source did not change during decode.
                        if source_key(row["path"],*stat(row["path"],stop.is_set))!=fp:
                            raise ReadError("Source changed during decoding")
                    for g in todo:
                        if stop.is_set():
                            raise Cancelled()
                        kind = None
                        try:
                            if g in model_errors:
                                kind = "model_unavailable"
                                raise RuntimeError(model_errors[g])
                            metadata, arrays = models[g](w,center)
                            with connect(cfg.data_dir) as db:
                                save(db,tid,g,versions[g],fp,metadata,arrays)
                                db.execute("INSERT OR IGNORE INTO job_success VALUES (?,?,?,?,?)",(jid,tid,g,versions[g],fp))
                            good += 1
                            p["groups"][g]["succeeded"] += 1
                        except Cancelled:
                            raise
                        except Unusable:
                            kind = "unusable_audio"
                        except Exception:
                            kind = kind or "analysis_error"
                        if kind:
                            message = model_errors.get(g,"No valid audio or feature prediction" if kind=="unusable_audio" else "Feature extraction failed")
                            with connect(cfg.data_dir) as db:
                                record_failure(db,tid,g,versions[g],fp,kind,message)
                            note(message)
                            bad += 1
                            p["groups"][g]["failed"] += 1
                    consecutive = 0
                except (ReadError,Unusable,OSError) as exc:
                    kind = "unusable_audio" if isinstance(exc,Unusable) else "read_error"
                    message = "No usable audio" if kind=="unusable_audio" else "Audio source unavailable, changed or timed out"
                    with connect(cfg.data_dir) as db:
                        if kind=="read_error":
                            observe(db,row,None)
                        for g in todo or groups:
                            record_failure(db,tid,g,versions[g],fp,kind,message)
                            p["groups"][g]["failed"] += 1
                    bad += len(todo or groups)
                    note(message)
                    consecutive = consecutive+1 if kind=="read_error" else 0
                p["processed"] += 1
                if bad:
                    p["partial" if good else "failed"] += 1
                elif cached==len(groups):
                    p["cached"] += 1
                elif good:
                    p["succeeded"] += 1
                elif not todo:
                    p["cached"] += 1
                if todo:
                    new_seconds += time.monotonic()-started
                    if not bad and good>cached:
                        new_tracks += 1
                report()
                if consecutive>=5:
                    note("Stopped after five consecutive source read errors; check SMB connectivity")
                    state = "failed"
                    break
            if model_errors and len(model_errors)==len(groups):
                state = "failed"
        except Cancelled:
            state = "cancelled"
        except Exception:
            note("Radio worker failed; check catalogue and local dependencies")
            state = "failed"
        finally:
            done.set()
            thread.join(3)
            p["stage"] = state
            p["elapsed"] = round(time.monotonic()-begin,3)
            update_job(jid,p,state,cfg.data_dir)
