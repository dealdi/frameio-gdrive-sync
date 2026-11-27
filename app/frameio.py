from __future__ import annotations

import re
from typing import Any

import httpx

from .auth import AuthManager

FRAMEIO_API_BASE = "https://api.frame.io"

UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
VIEW_URL_RE = re.compile(r"/view/([0-9a-fA-F-]{36})")
FILE_URL_RE = re.compile(r"/files?/([0-9a-fA-F-]{36})")


class FrameioAPIError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code


class FrameioClient:
    def __init__(self, auth: AuthManager) -> None:
        self.auth = auth

    async def _request(
        self,
        user_id: str,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        token = await self.auth.get_valid_token(user_id, "frameio")
        url = f"{FRAMEIO_API_BASE}{path}"

        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.request(
                method,
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                },
            )
            if resp.status_code == 401:
                token = await self.auth.get_valid_token(user_id, "frameio", force_refresh=True)
                resp = await client.request(
                    method,
                    url,
                    params=params,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Accept": "application/json",
                    },
                )

        if resp.status_code >= 400:
            raise FrameioAPIError(resp.status_code, f"Frame.io API error {resp.status_code}: {resp.text}")
        return resp.json()

    async def list_accounts(self, user_id: str) -> list[dict[str, Any]]:
        payload = await self._request(user_id, "GET", "/v4/accounts")
        return payload.get("data", [])

    async def list_workspaces(self, user_id: str, account_id: str) -> list[dict[str, Any]]:
        payload = await self._request(
            user_id, "GET", f"/v4/accounts/{account_id}/workspaces", params={"page_size": 100}
        )
        return payload.get("data", [])

    async def list_projects(self, user_id: str, account_id: str, workspace_id: str) -> list[dict[str, Any]]:
        if workspace_id == "__invited__":
            return await self.list_invited_projects(user_id, account_id)
        payload = await self._request(
            user_id,
            "GET",
            f"/v4/accounts/{account_id}/workspaces/{workspace_id}/projects",
            params={"page_size": 100},
        )
        return payload.get("data", [])

    async def list_invited_projects(self, user_id: str, account_id: str) -> list[dict[str, Any]]:
        try:
            payload = await self._request(
                user_id,
                "GET",
                f"/v4/accounts/{account_id}/invited_projects",
                params={"page_size": 100},
            )
            return payload.get("data", [])
        except FrameioAPIError as exc:
            if exc.status_code in (403, 404):
                return []
            raise

    async def list_folder_children(
        self,
        user_id: str,
        account_id: str,
        folder_id: str,
        after: str | None = None,
        page_size: int = 100,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page_size": page_size, "include": "media_links.thumbnail"}
        if after:
            params["after"] = after
        try:
            payload = await self._request(
                user_id, "GET", f"/v4/accounts/{account_id}/folders/{folder_id}/children", params=params
            )
        except FrameioAPIError as exc:
            if exc.status_code in (400, 422):
                params.pop("include", None)
                payload = await self._request(
                    user_id, "GET", f"/v4/accounts/{account_id}/folders/{folder_id}/children", params=params
                )
            else:
                raise
        return {
            "items": [self._normalize_item(item) for item in payload.get("data", [])],
            "next_after": self._extract_next_after(payload),
        }

    async def list_version_stack_children(
        self,
        user_id: str,
        account_id: str,
        stack_id: str,
        after: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"page_size": 100, "include": "media_links.thumbnail"}
        if after:
            params["after"] = after
        try:
            payload = await self._request(
                user_id, "GET", f"/v4/accounts/{account_id}/version_stacks/{stack_id}/children", params=params
            )
        except FrameioAPIError as exc:
            if exc.status_code in (400, 422):
                params.pop("include", None)
                payload = await self._request(
                    user_id, "GET", f"/v4/accounts/{account_id}/version_stacks/{stack_id}/children", params=params
                )
            else:
                raise
        return {
            "items": [self._normalize_item(item) for item in payload.get("data", [])],
            "next_after": self._extract_next_after(payload),
        }

    async def get_file(
        self,
        user_id: str,
        account_id: str,
        file_id: str,
        include_original: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if include_original:
            params["include"] = "media_links.original,media_links.thumbnail"
        try:
            payload = await self._request(
                user_id, "GET", f"/v4/accounts/{account_id}/files/{file_id}", params=params
            )
        except FrameioAPIError as exc:
            if include_original and exc.status_code in (400, 422):
                payload = await self._request(
                    user_id,
                    "GET",
                    f"/v4/accounts/{account_id}/files/{file_id}",
                    params={"include": "media_links.original"},
                )
            else:
                raise
        data = payload.get("data", payload)
        return self._normalize_item(data)

    @staticmethod
    def extract_file_id(url_or_id: str) -> str:
        text = url_or_id.strip()
        for pattern in (VIEW_URL_RE, FILE_URL_RE):
            m = pattern.search(text)
            if m:
                return m.group(1)
        uuids = UUID_RE.findall(text)
        if uuids:
            # In URLs like /project/{project_id}/view/{file_id}, the last UUID is the file
            return uuids[-1]
        raise ValueError("Could not find a Frame.io file ID in that URL or input.")

    async def resolve_url(self, user_id: str, url_or_id: str, account_id: str | None = None) -> dict[str, Any]:
        file_id = self.extract_file_id(url_or_id)
        all_account_ids = [a["id"] for a in await self.list_accounts(user_id)]
        if account_id:
            account_ids = [account_id] + [aid for aid in all_account_ids if aid != account_id]
        else:
            account_ids = all_account_ids

        last_err: Exception | None = None
        for acc_id in account_ids:
            try:
                file_obj = await self.get_file(user_id, acc_id, file_id, include_original=False)
                return {"account_id": acc_id, "file": file_obj}
            except FrameioAPIError as exc:
                last_err = exc
                if exc.status_code not in (403, 404):
                    raise

        raise FrameioAPIError(404, f"File {file_id} not found in your Frame.io accounts ({last_err})")

    @staticmethod
    def _extract_next_after(payload: dict[str, Any]) -> str | None:
        links = payload.get("links") or {}
        next_link = links.get("next")
        if not next_link:
            return None
        m = re.search(r"[?&]after=([^&]+)", next_link)
        return m.group(1) if m else None

    @staticmethod
    def _normalize_item(item: dict[str, Any]) -> dict[str, Any]:
        media_links = item.get("media_links") or {}
        thumb = media_links.get("thumbnail") or {}
        original = media_links.get("original") or {}
        return {
            "id": item.get("id"),
            "type": item.get("type", "file"),
            "name": item.get("name") or "Untitled",
            "file_size": int(item.get("file_size") or 0),
            "media_type": item.get("media_type") or "",
            "status": item.get("status") or "",
            "view_url": item.get("view_url") or "",
            "thumbnail_url": thumb.get("url") or thumb.get("download_url") or "",
            "download_url": original.get("download_url") or original.get("url") or "",
            "created_at": item.get("created_at") or "",
            "updated_at": item.get("updated_at") or "",
        }
