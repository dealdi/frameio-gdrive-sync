from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from typing import Any

import httpx

from .config import Settings
from .db import Database, utc_now_iso
from .frameio import FrameioClient
from .gdrive import GDriveAPIError, GDriveClient

logger = logging.getLogger(__name__)


class JobCancelled(Exception):
    pass


class TransferManager:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        frameio: FrameioClient,
        gdrive: GDriveClient,
    ) -> None:
        self.db = db
        self.settings = settings
        self.frameio = frameio
        self.gdrive = gdrive

        self._queue: asyncio.Queue[str] = asyncio.Queue()
        self._workers: list[asyncio.Task[None]] = []
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}

    async def start(self) -> None:
        queued_ids = await self.db.list_queued_job_ids()
        for jid in queued_ids:
            await self._queue.put(jid)

        for i in range(self.settings.max_concurrent_transfers):
            task = asyncio.create_task(self._worker_loop(i))
            self._workers.append(task)

    async def stop(self) -> None:
        for ev in self._cancel_events.values():
            ev.set()
        for task in self._workers:
            task.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers.clear()

    def subscribe(self, user_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        self._subscribers.setdefault(user_id, set()).add(q)
        return q

    def unsubscribe(self, user_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(user_id)
        if subs:
            subs.discard(q)
            if not subs:
                self._subscribers.pop(user_id, None)

    def broadcast(self, event_type: str, payload: dict[str, Any], user_id: str) -> None:
        subs = self._subscribers.get(user_id)
        if not subs:
            return
        msg = {"type": event_type, "data": payload}
        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for q in subs:
            try:
                q.put_nowait(msg)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            subs.discard(q)

    async def enqueue_file(
        self,
        *,
        user_id: str,
        account_id: str,
        file_id: str,
        file_name: str,
        file_size: int,
        media_type: str,
        view_url: str,
        gdrive_folder_id: str,
        gdrive_folder_name: str,
        triggered_by: str,
    ) -> dict[str, Any]:
        job = await self.db.create_job(
            {
                "id": str(uuid.uuid4()),
                "user_id": user_id,
                "status": "queued",
                "frameio_account_id": account_id,
                "frameio_file_id": file_id,
                "frameio_file_name": file_name,
                "frameio_media_type": media_type,
                "frameio_view_url": view_url,
                "gdrive_folder_id": gdrive_folder_id,
                "gdrive_folder_name": gdrive_folder_name,
                "total_bytes": file_size,
                "triggered_by": triggered_by,
                "created_at": utc_now_iso(),
            }
        )
        await self._queue.put(job["id"])
        self.broadcast("job_update", job, user_id=user_id)
        return job

    async def cancel_job(self, job_id: str, user_id: str) -> dict[str, Any] | None:
        job = await self.db.get_job(job_id)
        if not job or job["user_id"] != user_id:
            return None
        if job["status"] == "queued":
            updated = await self.db.update_job(
                job_id,
                status="cancelled",
                speed_bps=0,
                completed_at=utc_now_iso(),
            )
            if updated:
                self.broadcast("job_update", updated, user_id=user_id)
            return updated
        if job["status"] == "running":
            ev = self._cancel_events.get(job_id)
            if ev:
                ev.set()
            return job
        return job

    async def retry_job(self, job_id: str, user_id: str) -> dict[str, Any] | None:
        job = await self.db.get_job(job_id)
        if not job or job["user_id"] != user_id:
            return None
        if job["status"] in ("queued", "running"):
            return job
        updated = await self.db.update_job(
            job_id,
            status="queued",
            transferred_bytes=0,
            speed_bps=0,
            error_message=None,
            gdrive_file_id=None,
            gdrive_web_view_link=None,
            started_at=None,
            completed_at=None,
        )
        if updated:
            await self._queue.put(job_id)
            self.broadcast("job_update", updated, user_id=user_id)
        return updated

    async def _worker_loop(self, worker_idx: int) -> None:
        logger.info("Transfer worker %d started", worker_idx)
        while True:
            job_id = await self._queue.get()
            try:
                await self._process_job(job_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unhandled error in worker %d for job %s: %s", worker_idx, job_id, exc)
            finally:
                self._queue.task_done()

    async def _process_job(self, job_id: str) -> None:
        job = await self.db.get_job(job_id)
        if not job or job["status"] != "queued":
            return

        user_id = job["user_id"]
        cancel_event = asyncio.Event()
        self._cancel_events[job_id] = cancel_event
        upload_uri: str | None = None

        try:
            job = await self.db.update_job(
                job_id,
                status="running",
                started_at=utc_now_iso(),
                error_message=None,
                transferred_bytes=0,
                speed_bps=0,
            )
            assert job is not None
            self.broadcast("job_update", job, user_id=user_id)

            # 1. Fetch fresh Frame.io file metadata + original download URL using this user's token
            file_info = await self.frameio.get_file(
                user_id,
                job["frameio_account_id"],
                job["frameio_file_id"],
                include_original=True,
            )
            download_url = file_info.get("download_url")
            if not download_url:
                raise RuntimeError("Frame.io did not return an original download_url for this file.")

            total_bytes = int(file_info.get("file_size") or job["total_bytes"] or 0)
            media_type = file_info.get("media_type") or job.get("frameio_media_type") or "application/octet-stream"
            desired_name = file_info.get("name") or job["frameio_file_name"]

            timeout = httpx.Timeout(connect=30.0, read=180.0, write=180.0, pool=30.0)
            async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
                if total_bytes <= 0:
                    head_resp = await client.head(download_url)
                    if head_resp.status_code < 400 and head_resp.headers.get("content-length"):
                        total_bytes = int(head_resp.headers["content-length"])
                if total_bytes <= 0:
                    raise RuntimeError("Could not determine file size for transfer.")

                # 2. Deduplicate filename in this user's Drive folder (rename strategy: foo.mp4 -> foo (1).mp4)
                final_name = await self.gdrive.resolve_unique_filename(
                    user_id, job["gdrive_folder_id"], desired_name
                )
                job = await self.db.update_job(
                    job_id,
                    total_bytes=total_bytes,
                    final_file_name=final_name,
                    frameio_media_type=media_type,
                )
                assert job is not None
                self.broadcast("job_update", job, user_id=user_id)

                # 3. Start Google Drive resumable upload session using this user's token
                upload_uri = await self.gdrive.init_resumable_upload(
                    user_id=user_id,
                    folder_id=job["gdrive_folder_id"],
                    filename=final_name,
                    mime_type=media_type,
                    total_bytes=total_bytes,
                )

                # 4. Stream in aligned chunks directly from Frame.io S3 -> Google Drive
                chunk_size = self.settings.chunk_size_bytes
                offset = 0
                drive_result: dict[str, Any] | None = None
                start_ts = time.monotonic()

                while offset < total_bytes:
                    if cancel_event.is_set():
                        raise JobCancelled()

                    end = min(offset + chunk_size - 1, total_bytes - 1)
                    chunk, download_url = await self._download_range_with_retry(
                        client=client,
                        user_id=user_id,
                        account_id=job["frameio_account_id"],
                        file_id=job["frameio_file_id"],
                        download_url=download_url,
                        start=offset,
                        end=end,
                        cancel_event=cancel_event,
                    )

                    if cancel_event.is_set():
                        raise JobCancelled()

                    next_offset, drive_result = await self._upload_chunk_with_retry(
                        client=client,
                        upload_uri=upload_uri,
                        chunk=chunk,
                        start=offset,
                        total_bytes=total_bytes,
                        cancel_event=cancel_event,
                    )
                    offset = next_offset

                    elapsed = max(0.05, time.monotonic() - start_ts)
                    speed_bps = int(offset / elapsed)
                    job = await self.db.update_job(
                        job_id,
                        transferred_bytes=offset,
                        speed_bps=speed_bps,
                    )
                    if job:
                        self.broadcast("job_update", job, user_id=user_id)

                if drive_result is None:
                    raise RuntimeError("Upload finished all bytes without receiving Google Drive file metadata.")

                drive_id = drive_result.get("id")
                web_link = drive_result.get("webViewLink") or (
                    f"https://drive.google.com/file/d/{drive_id}/view" if drive_id else None
                )
                job = await self.db.update_job(
                    job_id,
                    status="completed",
                    transferred_bytes=total_bytes,
                    speed_bps=0,
                    gdrive_file_id=drive_id,
                    gdrive_web_view_link=web_link,
                    completed_at=utc_now_iso(),
                )
                if job:
                    self.broadcast("job_update", job, user_id=user_id)

        except JobCancelled:
            if upload_uri:
                try:
                    async with httpx.AsyncClient(timeout=15.0) as cleanup_client:
                        await cleanup_client.delete(upload_uri)
                except Exception:
                    pass
            job = await self.db.update_job(
                job_id,
                status="cancelled",
                speed_bps=0,
                completed_at=utc_now_iso(),
            )
            if job:
                self.broadcast("job_update", job, user_id=user_id)

        except Exception as exc:
            logger.exception("Job %s failed: %s", job_id, exc)
            job = await self.db.update_job(
                job_id,
                status="failed",
                speed_bps=0,
                error_message=str(exc)[:1000],
                completed_at=utc_now_iso(),
            )
            if job:
                self.broadcast("job_update", job, user_id=user_id)
        finally:
            self._cancel_events.pop(job_id, None)

    async def _download_range_with_retry(
        self,
        *,
        client: httpx.AsyncClient,
        user_id: str,
        account_id: str,
        file_id: str,
        download_url: str,
        start: int,
        end: int,
        cancel_event: asyncio.Event,
    ) -> tuple[bytes, str]:
        expected_len = end - start + 1
        current_url = download_url

        for attempt in range(5):
            if cancel_event.is_set():
                raise JobCancelled()
            try:
                resp = await client.get(current_url, headers={"Range": f"bytes={start}-{end}"})
                if resp.status_code in (401, 403):
                    logger.info("Signed Frame.io download URL returned %d, refreshing URL", resp.status_code)
                    fresh = await self.frameio.get_file(user_id, account_id, file_id, include_original=True)
                    current_url = fresh.get("download_url") or current_url
                    continue
                if resp.status_code in (200, 206):
                    content = resp.content
                    if resp.status_code == 200 and start == 0 and len(content) >= expected_len:
                        return content[start : end + 1], current_url
                    if len(content) == expected_len:
                        return content, current_url
                    raise RuntimeError(
                        f"Short read from Frame.io ({len(content)} bytes, expected {expected_len})"
                    )
                if resp.status_code in (429, 500, 502, 503, 504):
                    await asyncio.sleep(min(2**attempt, 15))
                    continue
                raise RuntimeError(f"Frame.io download failed ({resp.status_code}): {resp.text[:300]}")
            except (httpx.HTTPError, RuntimeError):
                if attempt == 4:
                    raise
                await asyncio.sleep(min(2**attempt, 15))

        raise RuntimeError("Exceeded max retries downloading chunk from Frame.io.")

    async def _upload_chunk_with_retry(
        self,
        *,
        client: httpx.AsyncClient,
        upload_uri: str,
        chunk: bytes,
        start: int,
        total_bytes: int,
        cancel_event: asyncio.Event,
    ) -> tuple[int, dict[str, Any] | None]:
        end = start + len(chunk) - 1
        chunk_len = len(chunk)

        for attempt in range(5):
            if cancel_event.is_set():
                raise JobCancelled()
            try:
                resp = await client.put(
                    upload_uri,
                    headers={
                        "Content-Length": str(chunk_len),
                        "Content-Range": f"bytes {start}-{end}/{total_bytes}",
                    },
                    content=chunk,
                )
                if resp.status_code in (200, 201):
                    return total_bytes, resp.json()
                if resp.status_code == 308:
                    range_hdr = resp.headers.get("range", "")
                    m = re.match(r"bytes=0-(\d+)", range_hdr)
                    if m:
                        return int(m.group(1)) + 1, None
                    return end + 1, None
                if resp.status_code in (429, 500, 502, 503, 504):
                    await asyncio.sleep(min(2**attempt, 15))
                    committed = await self.gdrive.query_upload_offset(client, upload_uri, total_bytes)
                    if committed > start:
                        return committed, None
                    continue
                raise GDriveAPIError(
                    resp.status_code,
                    f"Google Drive chunk upload failed ({resp.status_code}): {resp.text[:300]}",
                )
            except httpx.HTTPError:
                if attempt == 4:
                    raise
                await asyncio.sleep(min(2**attempt, 15))
                try:
                    committed = await self.gdrive.query_upload_offset(client, upload_uri, total_bytes)
                    if committed > start:
                        return committed, None
                except Exception:
                    pass

        raise RuntimeError("Exceeded max retries uploading chunk to Google Drive.")
