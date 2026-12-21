"""Internal API of the database VM for the OCR leader VM (azure.role: database).

    GET  /internal/ocr/ping                      who am I, database reachable
    GET  /internal/ocr/due?republish_after=s     tasks to publish (pending or quiet)
    GET  /internal/ocr/tasks/{id}                one task row (410: unknown)
    POST /internal/ocr/tasks/{id}                change status/worker/result columns only
    GET  /internal/ocr/tasks/{id}/part[?check=1] the task's PDF part (410: changed or gone);
         &part=N   part N of an extract job; part=cache  the OCR cache it sends along
    POST /internal/ocr/leader                    leader status (shown in /api/ocr/status)

Not under /api, so the Express UI gateway never forwards it. Reachable only from the leader:
the network security group allows the API port from the leader's address alone, and
azure.leader_ips (STOCKSECTORS_LEADER_IPS) is checked here as well.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from stocksectors import db
from stocksectors.config import get_config

router = APIRouter(prefix="/internal/ocr")


def _guard(request: Request):
    """Only on the database VM, only from the leader."""
    from stocksectors import ocr
    from stocksectors.azure_cloud import coordinator, settings as settings_mod
    settings = settings_mod.load()
    if settings.role != "database" or not ocr.remote():
        raise HTTPException(404, "not the database VM (azure.role: database, ocr.backend: azure)")
    allowed = settings.allowed_leader_ips
    client = request.client.host if request.client else ""
    if allowed and client not in allowed:
        raise HTTPException(403, f"{client} is not an OCR leader address")
    if request.method != "GET" and request.headers.get("x-requested-with") != "stocksectors":
        raise HTTPException(403, "missing X-Requested-With: stocksectors")
    return coordinator.get()


@router.get("/ping")
def ping(coord=Depends(_guard)):
    conn = db.connect(get_config().db_path, check_same_thread=False, readonly=True)
    try:
        n = conn.execute("SELECT COUNT(*) FROM ocr_tasks").fetchone()[0]
    finally:
        conn.close()
    return {"role": coord.role, "tasks": n, "time": db.now()}


@router.get("/due")
def due(republish_after: float = 7200, limit: int = 500, coord=Depends(_guard)):
    return coord.store.due(republish_after, min(max(1, limit), 500))


@router.get("/tasks/{task_id}")
def task(task_id: str, coord=Depends(_guard)):
    row = coord.store.get(task_id)
    if row is None:
        raise HTTPException(410, f"unknown task {task_id}")
    return row


@router.post("/tasks/{task_id}")
def update_task(task_id: str, cols: dict, coord=Depends(_guard)):
    if coord.store.get(task_id) is None:
        raise HTTPException(410, f"unknown task {task_id}")
    try:
        coord.store.update(task_id, **cols)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    return {"ok": True}


@router.get("/tasks/{task_id}/part")
def task_part(task_id: str, check: int = 0, part: str | None = None, coord=Depends(_guard)):
    row = coord.store.get(task_id)
    media = "application/pdf"
    if row is None:
        path = None
    elif part == "cache":
        path, media = coord.store.cache_path(row), "application/json"
    elif part is not None:
        try:
            prow = coord.store.extract_part_row(row, int(part))
        except ValueError:
            raise HTTPException(400, "part must be a number or cache") from None
        path = coord.store.part_path(prow) if prow is not None else None
    else:
        path = coord.store.part_path(row)
    if path is None:
        raise HTTPException(410, "the task's file changed or is gone")
    if check:
        return Response(status_code=204)
    return FileResponse(path, media_type=media)


class LeaderState(BaseModel):
    leader_id: str | None = None
    build: str | None = None
    last_pump: str | None = None
    last_error: str | None = None
    published: int | None = None
    dispatched: int | None = None


@router.post("/leader")
def leader(state: LeaderState, coord=Depends(_guard)):
    coord.note_leader(state.model_dump())
    return {"ok": True}
