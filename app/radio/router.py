"""Authenticated radio phase-one routes; no imports of worker or ML."""
from fastapi import APIRouter, HTTPException, Request
from typing import Literal
from app.config import settings
from .jobs import JobSpec, launch, coverage
from .store import status, cancel, Conflict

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
