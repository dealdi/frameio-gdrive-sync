from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import Settings
from .db import Database

logger = logging.getLogger(__name__)

ADOBE_AUTH_URL = "https://ims-na1.adobelogin.com/ims/authorize/v2"
ADOBE_TOKEN_URL = "https://ims-na1.adobelogin.com/ims/token/v3"
ADOBE_SCOPES = "offline_access,openid,email,profile,additional_info.roles"

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPES = "https://www.googleapis.com/auth/drive https://www.googleapis.com/auth/userinfo.email"


class AuthError(RuntimeError):
    pass


class AuthManager:
    def __init__(self, db: Database, settings: Settings) -> None:
        self.db = db
        self.settings = settings
        self._locks: dict[tuple[str, str], asyncio.Lock] = {}
        self._keepalive_task: asyncio.Task[None] | None = None

    def _lock(self, user_id: str, provider: str) -> asyncio.Lock:
        key = (user_id, provider)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def start_keepalive(self) -> None:
        if self._keepalive_task is None:
            self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def stop_keepalive(self) -> None:
        if self._keepalive_task is not None:
            self._keepalive_task.cancel()
            try:
                await self._keepalive_task
            except asyncio.CancelledError:
                pass
            self._keepalive_task = None

    async def _keepalive_loop(self) -> None:
        # Proactively rotate every connected user's Adobe IMS refresh token every 12h
        # so the 14-day rolling window stays alive.
        while True:
            try:
                await asyncio.sleep(12 * 3600)
                if not self.settings.frameio_configured:
                    continue
                tokens = await self.db.list_tokens_by_provider("frameio")
                for tok in tokens:
                    if not tok.get("refresh_token"):
                        continue
                    uid = tok["user_id"]
                    try:
                        logger.info("Running proactive Frame.io token refresh keepalive for %s", uid)
                        await self.refresh_token(uid, "frameio", force=True)
                    except Exception as exc:
                        logger.warning("Frame.io keepalive refresh failed for %s: %s", uid, exc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Frame.io keepalive loop error: %s", exc)

    def _adobe_basic_auth(self) -> str:
        raw = f"{self.settings.frameio_client_id}:{self.settings.frameio_client_secret}".encode("utf-8")
        return "Basic " + base64.b64encode(raw).decode("ascii")

    async def build_authorize_url(self, user_id: str, provider: str, redirect_uri: str) -> str:
        state = secrets.token_urlsafe(32)
        await self.db.create_oauth_state(state, user_id, provider)

        if provider == "frameio":
            if not self.settings.frameio_configured:
                raise AuthError("FRAMEIO_CLIENT_ID and FRAMEIO_CLIENT_SECRET are not configured in .env")
            params = {
                "client_id": self.settings.frameio_client_id,
                "redirect_uri": redirect_uri,
                "scope": ADOBE_SCOPES,
                "response_type": "code",
                "state": state,
            }
            return f"{ADOBE_AUTH_URL}?{urlencode(params)}"

        if provider == "google":
            if not self.settings.google_configured:
                raise AuthError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are not configured in .env")
            params = {
                "client_id": self.settings.google_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": GOOGLE_SCOPES,
                "access_type": "offline",
                "prompt": "consent",
                "include_granted_scopes": "true",
                "state": state,
            }
            return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"

        raise AuthError(f"Unknown provider: {provider}")

    async def handle_callback(
        self,
        user_id: str,
        provider: str,
        code: str,
        state: str,
        redirect_uri: str,
    ) -> dict[str, Any]:
        valid = await self.db.consume_oauth_state(state, user_id, provider)
        if not valid:
            raise AuthError("Invalid or expired OAuth state parameter. Please try connecting again.")

        async with httpx.AsyncClient(timeout=30.0) as client:
            if provider == "frameio":
                resp = await client.post(
                    ADOBE_TOKEN_URL,
                    headers={
                        "Authorization": self._adobe_basic_auth(),
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    data={
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    },
                )
                if resp.status_code >= 400:
                    raise AuthError(f"Adobe IMS token exchange failed ({resp.status_code}): {resp.text}")
                payload = resp.json()
                access_token = payload["access_token"]
                refresh_token = payload.get("refresh_token")
                expires_in = int(payload.get("expires_in", 3600))
                label = await self._fetch_frameio_label(client, access_token)
                await self.db.save_token(
                    user_id=user_id,
                    provider="frameio",
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expires_at=time.time() + expires_in,
                    account_label=label,
                    raw=payload,
                )
                return {"provider": "frameio", "account_label": label}

            if provider == "google":
                resp = await client.post(
                    GOOGLE_TOKEN_URL,
                    data={
                        "client_id": self.settings.google_client_id,
                        "client_secret": self.settings.google_client_secret,
                        "code": code,
                        "grant_type": "authorization_code",
                        "redirect_uri": redirect_uri,
                    },
                )
                if resp.status_code >= 400:
                    raise AuthError(f"Google OAuth token exchange failed ({resp.status_code}): {resp.text}")
                payload = resp.json()
                granted_scopes = set((payload.get("scope") or "").split())
                if "https://www.googleapis.com/auth/drive" not in granted_scopes:
                    raise AuthError(
                        "Google Drive permission was not checked. Click Connect on Google Drive again and tick the Google Drive access checkbox."
                    )
                access_token = payload["access_token"]
                refresh_token = payload.get("refresh_token")
                expires_in = int(payload.get("expires_in", 3600))
                label = await self._fetch_google_label(client, access_token)
                await self.db.save_token(
                    user_id=user_id,
                    provider="google",
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expires_at=time.time() + expires_in,
                    account_label=label,
                    raw=payload,
                )
                return {"provider": "google", "account_label": label}

        raise AuthError(f"Unknown provider: {provider}")

    async def _fetch_frameio_label(self, client: httpx.AsyncClient, access_token: str) -> str:
        try:
            resp = await client.get(
                "https://api.frame.io/v4/me",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code == 200:
                data = resp.json()
                user = data.get("data", data)
                return user.get("email") or user.get("name") or "Connected"
        except Exception as exc:
            logger.debug("Failed to fetch Frame.io /v4/me: %s", exc)
        return "Connected"

    async def _fetch_google_label(self, client: httpx.AsyncClient, access_token: str) -> str:
        try:
            resp = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            if resp.status_code == 200:
                data = resp.json()
                return data.get("email") or data.get("name") or "Connected"
        except Exception as exc:
            logger.debug("Failed to fetch Google userinfo: %s", exc)
        return "Connected"

    async def get_valid_token(self, user_id: str, provider: str, force_refresh: bool = False) -> str:
        token = await self.db.get_token(user_id, provider)
        if not token:
            raise AuthError(f"{provider} is not connected for {user_id}. Please click Connect in the UI.")

        if not force_refresh and token["expires_at"] > time.time() + 120:
            return token["access_token"]

        return await self.refresh_token(user_id, provider, force=force_refresh)

    async def refresh_token(self, user_id: str, provider: str, force: bool = False) -> str:
        async with self._lock(user_id, provider):
            token = await self.db.get_token(user_id, provider)
            if not token:
                raise AuthError(f"{provider} is not connected.")
            if not force and token["expires_at"] > time.time() + 120:
                return token["access_token"]

            refresh_tok = token.get("refresh_token")
            if not refresh_tok:
                raise AuthError(f"{provider} refresh token missing. Please reconnect {provider}.")

            async with httpx.AsyncClient(timeout=30.0) as client:
                if provider == "frameio":
                    resp = await client.post(
                        ADOBE_TOKEN_URL,
                        headers={
                            "Authorization": self._adobe_basic_auth(),
                            "Content-Type": "application/x-www-form-urlencoded",
                        },
                        data={
                            "grant_type": "refresh_token",
                            "refresh_token": refresh_tok,
                        },
                    )
                    if resp.status_code >= 400:
                        raise AuthError(
                            f"Frame.io token refresh failed ({resp.status_code}). Please reconnect Frame.io."
                        )
                    payload = resp.json()
                    access_token = payload["access_token"]
                    new_refresh = payload.get("refresh_token") or refresh_tok
                    expires_in = int(payload.get("expires_in", 3600))
                    await self.db.save_token(
                        user_id=user_id,
                        provider="frameio",
                        access_token=access_token,
                        refresh_token=new_refresh,
                        expires_at=time.time() + expires_in,
                        raw=payload,
                    )
                    return access_token

                if provider == "google":
                    resp = await client.post(
                        GOOGLE_TOKEN_URL,
                        data={
                            "client_id": self.settings.google_client_id,
                            "client_secret": self.settings.google_client_secret,
                            "refresh_token": refresh_tok,
                            "grant_type": "refresh_token",
                        },
                    )
                    if resp.status_code >= 400:
                        raise AuthError(
                            f"Google Drive token refresh failed ({resp.status_code}). Please reconnect Google Drive."
                        )
                    payload = resp.json()
                    access_token = payload["access_token"]
                    new_refresh = payload.get("refresh_token") or refresh_tok
                    expires_in = int(payload.get("expires_in", 3600))
                    await self.db.save_token(
                        user_id=user_id,
                        provider="google",
                        access_token=access_token,
                        refresh_token=new_refresh,
                        expires_at=time.time() + expires_in,
                        raw=payload,
                    )
                    return access_token

            raise AuthError(f"Unknown provider: {provider}")

    async def status(self, user_id: str) -> dict[str, Any]:
        fio = await self.db.get_token(user_id, "frameio")
        goog = await self.db.get_token(user_id, "google")
        return {
            "frameio": {
                "configured": self.settings.frameio_configured,
                "connected": fio is not None,
                "account_label": fio.get("account_label") if fio else None,
                "has_refresh_token": bool(fio and fio.get("refresh_token")),
                "expires_at": fio.get("expires_at") if fio else None,
            },
            "google": {
                "configured": self.settings.google_configured,
                "connected": goog is not None,
                "account_label": goog.get("account_label") if goog else None,
                "has_refresh_token": bool(goog and goog.get("refresh_token")),
                "expires_at": goog.get("expires_at") if goog else None,
            },
        }
