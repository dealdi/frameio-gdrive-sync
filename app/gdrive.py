from __future__ import annotations

import json
import os
import re
from typing import Any

import httpx

from .auth import AuthManager

GDRIVE_API_BASE = "https://www.googleapis.com/drive/v3"
GDRIVE_UPLOAD_BASE = "https://www.googleapis.com/upload/drive/v3"
FOLDER_MIME = "application/vnd.google-apps.folder"

FOLDER_URL_RE = re.compile(r"/folders/([a-zA-Z0-9_-]+)")
ID_PARAM_RE = re.compile(r"[?&]id=([a-zA-Z0-9_-]+)")
RAW_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{10,}$")


class GDriveAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


def _escape_drive_q(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class GDriveClient:
    def __init__(self, auth: AuthManager) -> None:
        self.auth = auth

    async def _request(
        self,
        user_id: str,
        method: str,
        url: str,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self.auth.get_valid_token(user_id, "google")
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                token = await self.auth.get_valid_token(user_id, "google", force_refresh=True)
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers={"Authorization": f"Bearer {token}"},
                )
        if resp.status_code >= 400:
            raise GDriveAPIError(resp.status_code, f"Google Drive API error {resp.status_code}: {resp.text}")
        return resp.json()

    async def list_folders(
        self,
        user_id: str,
        parent_id: str = "root",
        search: str | None = None,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        if search:
            escaped = _escape_drive_q(search.strip())
            q = f"mimeType = '{FOLDER_MIME}' and trashed = false and name contains '{escaped}'"
        else:
            escaped_parent = _escape_drive_q(parent_id)
            q = f"'{escaped_parent}' in parents and mimeType = '{FOLDER_MIME}' and trashed = false"

        params: dict[str, Any] = {
            "q": q,
            "fields": "nextPageToken,files(id,name,parents)",
            "orderBy": "name_natural",
            "pageSize": 100,
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        if page_token:
            params["pageToken"] = page_token
        payload = await self._request(user_id, "GET", f"{GDRIVE_API_BASE}/files", params=params)
        return {
            "folders": payload.get("files", []),
            "next_page_token": payload.get("nextPageToken"),
        }

    async def get_folder(self, user_id: str, folder_id: str) -> dict[str, Any]:
        if folder_id == "root":
            return {"id": "root", "name": "My Drive", "parents": []}
        payload = await self._request(
            user_id,
            "GET",
            f"{GDRIVE_API_BASE}/files/{folder_id}",
            params={
                "fields": "id,name,mimeType,parents",
                "supportsAllDrives": "true",
            },
        )
        if payload.get("mimeType") != FOLDER_MIME:
            raise GDriveAPIError(400, f"Google Drive item '{payload.get('name', folder_id)}' is not a folder.")
        return {
            "id": payload["id"],
            "name": payload["name"],
            "parents": payload.get("parents", []),
        }

    async def create_folder(self, user_id: str, parent_id: str, name: str) -> dict[str, Any]:
        clean = name.strip()
        if not clean:
            raise ValueError("Folder name cannot be empty.")
        payload = await self._request(
            user_id,
            "POST",
            f"{GDRIVE_API_BASE}/files",
            params={"fields": "id,name,parents", "supportsAllDrives": "true"},
            json_body={
                "name": clean,
                "mimeType": FOLDER_MIME,
                "parents": [parent_id],
            },
        )
        return payload

    @staticmethod
    def parse_folder_url_or_id(text: str) -> str:
        val = text.strip()
        if val.lower() in ("root", "my drive", "mydrive"):
            return "root"
        for pattern in (FOLDER_URL_RE, ID_PARAM_RE):
            m = pattern.search(val)
            if m:
                return m.group(1)
        if RAW_ID_RE.match(val):
            return val
        raise ValueError("Could not extract a Google Drive folder ID from that link or input.")

    async def resolve_unique_filename(self, user_id: str, folder_id: str, desired_name: str) -> str:
        stem, ext = os.path.splitext(desired_name)
        escaped_parent = _escape_drive_q(folder_id)
        escaped_stem = _escape_drive_q(stem)

        existing_names: set[str] = set()
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {
                "q": f"'{escaped_parent}' in parents and trashed = false and name contains '{escaped_stem}'",
                "fields": "nextPageToken,files(name)",
                "pageSize": 500,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            payload = await self._request(user_id, "GET", f"{GDRIVE_API_BASE}/files", params=params)
            for f in payload.get("files", []):
                if f.get("name"):
                    existing_names.add(f["name"])
            page_token = payload.get("nextPageToken")
            if not page_token:
                break

        if desired_name not in existing_names:
            return desired_name

        idx = 1
        while True:
            candidate = f"{stem} ({idx}){ext}"
            if candidate not in existing_names:
                return candidate
            idx += 1

    async def init_resumable_upload(
        self,
        user_id: str,
        folder_id: str,
        filename: str,
        mime_type: str,
        total_bytes: int,
    ) -> str:
        token = await self.auth.get_valid_token(user_id, "google")
        metadata = {"name": filename, "parents": [folder_id]}
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Type": mime_type or "application/octet-stream",
        }
        if total_bytes > 0:
            headers["X-Upload-Content-Length"] = str(total_bytes)

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{GDRIVE_UPLOAD_BASE}/files",
                params={
                    "uploadType": "resumable",
                    "fields": "id,name,webViewLink",
                    "supportsAllDrives": "true",
                },
                headers=headers,
                content=json.dumps(metadata).encode("utf-8"),
            )
            if resp.status_code == 401:
                token = await self.auth.get_valid_token(user_id, "google", force_refresh=True)
                headers["Authorization"] = f"Bearer {token}"
                resp = await client.post(
                    f"{GDRIVE_UPLOAD_BASE}/files",
                    params={
                        "uploadType": "resumable",
                        "fields": "id,name,webViewLink",
                        "supportsAllDrives": "true",
                    },
                    headers=headers,
                    content=json.dumps(metadata).encode("utf-8"),
                )

        if resp.status_code >= 400:
            raise GDriveAPIError(resp.status_code, f"Failed to start Drive upload ({resp.status_code}): {resp.text}")
        location = resp.headers.get("location")
        if not location:
            raise GDriveAPIError(500, "Google Drive resumable upload did not return a Location header.")
        return location

    async def query_upload_offset(self, client: httpx.AsyncClient, upload_uri: str, total_bytes: int) -> int:
        resp = await client.put(
            upload_uri,
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{total_bytes}",
            },
        )
        if resp.status_code in (200, 201):
            return total_bytes
        if resp.status_code == 308:
            range_hdr = resp.headers.get("range", "")
            m = re.match(r"bytes=0-(\d+)", range_hdr)
            if m:
                return int(m.group(1)) + 1
            return 0
        raise GDriveAPIError(resp.status_code, f"Drive upload status check failed ({resp.status_code}): {resp.text}")
