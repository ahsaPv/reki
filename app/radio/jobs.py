"""Job specification, local process launch, and read-only coverage."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, StrictInt
from app.config import settings
from .store import GROUPS, catalog, connect, digest, create_job, process_lock, update_job, requeue
from .weights import describe
from app.library_index import identity


class JobSpec(BaseModel):
    groups: list[Literal["clap","acoustic","style","mood"]] = Field(default_factory=lambda:list(GROUPS))
    windows: Literal[3,5,7] = 5
    device: Literal["auto","cpu","cuda"] = "auto"
    mode: Literal["sample","missing","rebuild","retry_failed"] = "sample"
    count: int = Field(default=20, ge=1, le=20000)
    seed: int = 0
    ids: list[StrictInt] | None = None
    include_ids: list[StrictInt] = Field(default_factory=list, max_length=200)

    class Config:
        extra = "forbid"

    def checked(self):
        if not self.groups or len(set(self.groups)) != len(self.groups):
            raise ValueError("Select distinct feature groups")
        if self.ids is not None and (self.mode != "sample" or not self.ids or
                                    any(i<0 or i>=2**63 for i in self.ids) or len(set(self.ids))!=len(self.ids)):
            raise ValueError("ids must be distinct local IDs for sample mode")
        if self.include_ids and (self.mode != "sample" or self.ids is not None or
                                 len(self.include_ids) > self.count or
                                 len(set(self.include_ids)) != len(self.include_ids) or
                                 any(i < 0 or i >= 2**63 for i in self.include_ids)):
            raise ValueError("include_ids must be distinct local IDs within sample count")
        return self.model_dump() if hasattr(self,"model_dump") else self.dict()


def launch(spec, cfg=settings):
    spec = spec.checked()
    if importlib.util.find_spec("numpy") is None:
        raise ValueError("Radio analysis needs the optional Full requirements-radio.txt; Lite can report coverage only")
    # Check only catalogue metadata, never audio or a network path from HTTP.
    if spec["ids"] or spec["include_ids"]:
        available = {r["id"] for r in catalog(cfg)}
        if spec["ids"] and not set(spec["ids"]).issubset(available):
            raise ValueError("Unknown local track ID")
        # Browser annotations can outlive a removed catalogue entry.
        spec["include_ids"] = [tid for tid in spec["include_ids"] if tid in available]
    with process_lock(cfg.data_dir):
        jid = create_job(spec, cfg.data_dir)
    spawn(jid,cfg)
    return jid


def resume(jid,cfg=settings):
    if importlib.util.find_spec("numpy") is None:
        raise ValueError("Radio analysis needs the optional Full requirements-radio.txt; Lite can report coverage only")
    with process_lock(cfg.data_dir):
        requeue(jid,cfg.data_dir)
    spawn(jid,cfg)
    return jid


def spawn(jid,cfg):
    try:
        kwargs = {"creationflags": subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS} if os.name=="nt" else {"start_new_session":True}
        env = dict(os.environ, REKI_BASE_DIR=str(cfg.base_dir), REKI_DATA_DIR=str(cfg.data_dir),
                   REKI_DB_PATH=str(cfg.db_path))
        subprocess.Popen([sys.executable,"-m","app.radio","worker",jid], cwd=Path(__file__).resolve().parents[2],
                         env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, **kwargs)
    except OSError:
        update_job(jid, {"error":"Could not start radio worker"}, "failed", cfg.data_dir)
        raise
    return jid


def profile(windows, cfg):
    groups = {g:describe(g,windows,cfg.data_dir/"radio_models") for g in GROUPS}
    return digest([windows,{g:i["version"] for g,i in groups.items()}]), groups


def coverage(windows=5,cfg=settings,selected=None):
    profile_id, groups = profile(windows, cfg)
    rows = {r["id"]:r for r in catalog(cfg)}
    with connect(cfg.data_dir) as db:
        source = {r["track_id"]:r for r in db.execute("SELECT * FROM sources")}
        current = {i:s["fingerprint"] for i,s in source.items() if i in rows and
                   s["path_key"]==digest(identity(rows[i]["path"])) and s["manifest"]==rows[i]["manifest"]
                   and s["fingerprint"]}
        available = {}
        for g, info in groups.items():
            version = info["version"]
            available[g] = {r[0] for r in db.execute("SELECT track_id,fingerprint FROM features WHERE group_name=? AND version=?",(g,version))
                            if current.get(r[0])==r[1] and r[0] in current}
            info["count"] = len(available[g])
            failure = db.execute("SELECT kind,message FROM (SELECT kind,message,updated FROM failures WHERE group_name=? AND version=? UNION ALL SELECT 'model_unavailable',message,updated FROM model_errors WHERE group_name=? AND version=?) ORDER BY updated DESC LIMIT 1",(g,version,g,version)).fetchone()
            info["last_error"] = dict(failure) if failure else None
        revision = db.execute("SELECT value FROM meta WHERE key='revision'").fetchone()[0]
    complete_count = len(set.intersection(*(available[g] for g in (selected or GROUPS))))
    catalogue_revision = digest([(i,identity(r["path"]),r["manifest"]) for i,r in rows.items()])
    return {"profile_id":profile_id,
            "catalogue_revision":catalogue_revision,"index_revision":digest([revision,catalogue_revision]),
            "windows":windows,"total":len(rows),"groups":groups,"revision":revision,"complete_count":complete_count,
            "freshness":"catalogue manifest and last worker source check; live SMB not checked by HTTP"}
