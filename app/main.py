from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import quote_plus

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .auth import AuthError, AuthManager
from .config import BASE_DIR, get_base_url, settings
from .db import Database
from .frameio import FrameioAPIError, FrameioClient
from .gdrive import GDriveAPIError, GDriveClient
from .transfer import TransferManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
logger = logging.getLogger(__name__)

db = Database(settings.db_path)
auth_manager = AuthManager(db, settings)
frameio_client = FrameioClient(auth_manager)
gdrive_client = GDriveClient(auth_manager)
transfer_manager = TransferManager(db, settings, frameio_client, gdrive_client)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await db.init()
    auth_manager.start_keepalive()
    await transfer_manager.start()
    yield
    await transfer_manager.stop()
    await auth_manager.stop_keepalive()
    await db.close()


app = FastAPI(title="Frame.io → Google Drive Sync", lifespan=lifespan)

STATIC_DIR = BASE_DIR / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _extract_user(request: Request) -> str:
    return (
        request.headers.get("tailscale-user-login")
        or request.headers.get("tailscale-user-name")
        or "local-user"
    ).strip()


def _handle_error(exc: Exception) -> HTTPException:
    if isinstance(exc, AuthError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, (FrameioAPIError, GDriveAPIError)):
        code = exc.status_code if 400 <= exc.status_code < 600 else 502
        return HTTPException(status_code=code, detail=str(exc))
    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=str(exc))
    return HTTPException(status_code=500, detail=str(exc))


# --- UI Entry ---

@app.get("/", response_class=HTMLResponse)
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health():
    return {"status": "ok"}


# --- Auth Routes (Per-User via Tailscale Identity) ---

@app.get("/api/auth/status")
async def auth_status(request: Request):
    user_id = _extract_user(request)
    base = get_base_url(request)
    st = await auth_manager.status(user_id)
    st["user"] = user_id
    st["callbacks"] = {
        "frameio": f"{base}/auth/frameio/callback",
        "google": f"{base}/auth/google/callback",
    }
    return st


@app.get("/auth/{provider}/start")
async def auth_start(provider: str, request: Request):
    if provider not in ("frameio", "google"):
        raise HTTPException(status_code=404, detail="Unknown provider")
    user_id = _extract_user(request)
    redirect_uri = f"{get_base_url(request)}/auth/{provider}/callback"
    try:
        url = await auth_manager.build_authorize_url(user_id, provider, redirect_uri)
        return RedirectResponse(url)
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/auth/{provider}/callback")
async def auth_callback(
    provider: str,
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    error_description: str | None = None,
):
    if error:
        msg = error_description or error
        return RedirectResponse(f"/?auth_error={quote_plus(msg[:300])}")
    if not code or not state:
        return RedirectResponse("/?auth_error=Missing+code+or+state")
    user_id = _extract_user(request)
    redirect_uri = f"{get_base_url(request)}/auth/{provider}/callback"
    try:
        await auth_manager.handle_callback(user_id, provider, code, state, redirect_uri)
        return RedirectResponse(f"/?connected={provider}")
    except Exception as exc:
        logger.exception("OAuth callback error for %s (user=%s)", provider, user_id)
        return RedirectResponse(f"/?auth_error={quote_plus(str(exc)[:300])}")


@app.post("/api/auth/{provider}/disconnect")
async def auth_disconnect(provider: str, request: Request):
    if provider not in ("frameio", "google"):
        raise HTTPException(status_code=404, detail="Unknown provider")
    user_id = _extract_user(request)
    await db.delete_token(user_id, provider)
    return {"ok": True}


# --- Frame.io Browse & Resolve Routes ---

@app.get("/api/frameio/accounts")
async def fio_accounts(request: Request):
    user_id = _extract_user(request)
    try:
        return {"accounts": await frameio_client.list_accounts(user_id)}
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/api/frameio/accounts/{account_id}/workspaces")
async def fio_workspaces(account_id: str, request: Request):
    user_id = _extract_user(request)
    try:
        workspaces = await frameio_client.list_workspaces(user_id, account_id)
        invited = await frameio_client.list_invited_projects(user_id, account_id)
        if invited:
            workspaces = list(workspaces) + [
                {"id": "__invited__", "name": f"Invited Projects ({len(invited)})"}
            ]
        return {"workspaces": workspaces}
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/api/frameio/accounts/{account_id}/workspaces/{workspace_id}/projects")
async def fio_projects(account_id: str, workspace_id: str, request: Request):
    user_id = _extract_user(request)
    try:
        return {"projects": await frameio_client.list_projects(user_id, account_id, workspace_id)}
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/api/frameio/accounts/{account_id}/folders/{folder_id}/children")
async def fio_folder_children(account_id: str, folder_id: str, request: Request, after: str | None = None):
    user_id = _extract_user(request)
    try:
        return await frameio_client.list_folder_children(user_id, account_id, folder_id, after=after)
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/api/frameio/accounts/{account_id}/version_stacks/{stack_id}/children")
async def fio_stack_children(account_id: str, stack_id: str, request: Request, after: str | None = None):
    user_id = _extract_user(request)
    try:
        return await frameio_client.list_version_stack_children(user_id, account_id, stack_id, after=after)
    except Exception as exc:
        raise _handle_error(exc)


class ResolveFrameioRequest(BaseModel):
    url: str
    account_id: str | None = None


@app.post("/api/frameio/resolve")
async def fio_resolve(body: ResolveFrameioRequest, request: Request):
    user_id = _extract_user(request)
    try:
        return await frameio_client.resolve_url(user_id, body.url, account_id=body.account_id)
    except Exception as exc:
        raise _handle_error(exc)


# --- Google Drive Browse & Resolve Routes ---

@app.get("/api/gdrive/folders")
async def gdrive_folders(
    request: Request,
    parent_id: str = Query(default="root"),
    q: str | None = Query(default=None),
    page_token: str | None = Query(default=None),
):
    user_id = _extract_user(request)
    try:
        return await gdrive_client.list_folders(user_id, parent_id=parent_id, search=q, page_token=page_token)
    except Exception as exc:
        raise _handle_error(exc)


@app.get("/api/gdrive/folders/{folder_id}")
async def gdrive_get_folder(folder_id: str, request: Request):
    user_id = _extract_user(request)
    try:
        return await gdrive_client.get_folder(user_id, folder_id)
    except Exception as exc:
        raise _handle_error(exc)


class CreateFolderRequest(BaseModel):
    parent_id: str = "root"
    name: str


@app.post("/api/gdrive/folders")
async def gdrive_create_folder(body: CreateFolderRequest, request: Request):
    user_id = _extract_user(request)
    try:
        return await gdrive_client.create_folder(user_id, body.parent_id, body.name)
    except Exception as exc:
        raise _handle_error(exc)


class ResolveGDriveRequest(BaseModel):
    url: str


@app.post("/api/gdrive/resolve")
async def gdrive_resolve(body: ResolveGDriveRequest, request: Request):
    user_id = _extract_user(request)
    try:
        folder_id = gdrive_client.parse_folder_url_or_id(body.url)
        return await gdrive_client.get_folder(user_id, folder_id)
    except Exception as exc:
        raise _handle_error(exc)


# --- Transfer Job Routes (Per-User Scoped) ---

class TransferFileSpec(BaseModel):
    account_id: str
    file_id: str
    file_name: str
    file_size: int = 0
    media_type: str = ""
    view_url: str = ""


class CreateJobsRequest(BaseModel):
    files: list[TransferFileSpec] = Field(min_length=1)
    gdrive_folder_id: str
    gdrive_folder_name: str = "My Drive"


@app.get("/api/jobs")
async def list_jobs(request: Request, limit: int = Query(default=100, ge=1, le=500)):
    user_id = _extract_user(request)
    return {"jobs": await db.list_jobs(user_id=user_id, limit=limit)}


@app.post("/api/jobs")
async def create_jobs(body: CreateJobsRequest, request: Request):
    user_id = _extract_user(request)
    created: list[dict[str, Any]] = []
    for f in body.files:
        job = await transfer_manager.enqueue_file(
            user_id=user_id,
            account_id=f.account_id,
            file_id=f.file_id,
            file_name=f.file_name,
            file_size=f.file_size,
            media_type=f.media_type,
            view_url=f.view_url,
            gdrive_folder_id=body.gdrive_folder_id,
            gdrive_folder_name=body.gdrive_folder_name,
            triggered_by=user_id,
        )
        created.append(job)
    return {"jobs": created}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request):
    user_id = _extract_user(request)
    job = await transfer_manager.cancel_job(job_id, user_id=user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.post("/api/jobs/{job_id}/retry")
async def retry_job(job_id: str, request: Request):
    user_id = _extract_user(request)
    job = await transfer_manager.retry_job(job_id, user_id=user_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str, request: Request):
    user_id = _extract_user(request)
    job = await db.get_job(job_id)
    if not job or job["user_id"] != user_id:
        raise HTTPException(status_code=404, detail="Job not found")
    if job["status"] == "running":
        raise HTTPException(status_code=409, detail="Cancel the running job before deleting it.")
    await db.delete_job(job_id)
    transfer_manager.broadcast("job_deleted", {"id": job_id}, user_id=user_id)
    return {"ok": True}


@app.get("/api/events")
async def sse_events(request: Request):
    user_id = _extract_user(request)
    q = transfer_manager.subscribe(user_id)

    async def event_stream():
        try:
            yield "event: connected\ndata: {}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    msg = await asyncio.wait_for(q.get(), timeout=20.0)
                    yield f"event: {msg['type']}\ndata: {json.dumps(msg['data'])}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            transfer_manager.unsubscribe(user_id, q)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
