"""Authenticated radio routes; no imports of worker or ML."""
import sqlite3
import importlib.util

from fastapi import APIRouter, HTTPException, Request

from app.config import settings

from .jobs import JobSpec, coverage, launch, resume
from .requests import PRESETS, Next, Preview
from .store import Conflict, cancel, status

router = APIRouter(prefix="/api/radio", tags=["radio"])


def owner(request):
    if request.state.user != settings.default_username:
        raise HTTPException(403,"Only the configured owner may manage radio jobs")


@router.get("/features")
def features(windows:int=5):
    if windows not in (3,5,7):
        raise HTTPException(422,"windows must be 3, 5 or 7")
    return coverage(windows)


@router.post("/jobs",status_code=202)
def start(spec:JobSpec,request:Request):
    owner(request)
    try:
        return {"id":launch(spec)}
    except Conflict as exc:
        raise HTTPException(409,str(exc))
    except ValueError as exc:
        raise HTTPException(422,str(exc))


@router.get("/jobs/current")
def current():
    return status()


@router.get("/jobs/{jid}")
def get(jid:str):
    result = status(jid)
    if not result:
        raise HTTPException(404,"Unknown radio job")
    return result


@router.post("/jobs/{jid}/cancel",status_code=202)
def stop(jid:str,request:Request):
    owner(request)
    if not cancel(jid):
        raise HTTPException(409,"No active job with that ID")
    return {"id":jid,"cancel_requested":True}


@router.get("/presets")
def presets():
    return PRESETS


def radio_response(request, spec):
    try:
        from .service import RadioError, recommend
    except ImportError as exc:
        raise HTTPException(503, "Для радио требуется NumPy из сборки Full") from exc
    try:
        return recommend(spec, request.state.user)
    except RadioError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, sqlite3.Error) as exc:
        raise HTTPException(503, "Каталог или индекс радио временно недоступен") from exc


# Synchronous FastAPI handlers run in the worker pool, off the event loop.
@router.post("/preview")
def preview(spec: Preview, request: Request):
    return radio_response(request, spec)


@router.post("/next")
def next_batch(spec: Next, request: Request):
    return radio_response(request, spec)


@router.get("/capabilities")
def capabilities(request: Request):
    try:
        full = importlib.util.find_spec("numpy") is not None
    except (ImportError, ValueError):
        full = False
    return {"owner": request.state.user == settings.default_username, "full": full}


@router.post("/jobs/{jid}/resume", status_code=202)
def resume_job(jid: str, request: Request):
    owner(request)
    try:
        return {"id": resume(jid)}
    except Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
