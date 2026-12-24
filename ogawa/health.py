"""Health-check route."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .db import check_db
from .errors import StorageError

router = APIRouter()


@router.get("/healthz")
def healthz(request: Request) -> JSONResponse:
    try:
        ok = check_db(request.app.state.db_path)
    except StorageError:
        ok = False
    if ok:
        return JSONResponse({"status": "ok"})
    return JSONResponse({"status": "error"}, status_code=503)
