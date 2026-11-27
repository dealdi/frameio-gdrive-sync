from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def init(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")

        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS oauth_tokens (
                user_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                access_token TEXT NOT NULL,
                refresh_token TEXT,
                expires_at REAL NOT NULL,
                account_label TEXT,
                raw_json TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, provider)
            );

            CREATE TABLE IF NOT EXISTS oauth_states (
                state TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                provider TEXT NOT NULL,
                created_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL DEFAULT 'local-user',
                status TEXT NOT NULL,
                frameio_account_id TEXT NOT NULL,
                frameio_file_id TEXT NOT NULL,
                frameio_file_name TEXT NOT NULL,
                frameio_media_type TEXT,
                frameio_view_url TEXT,
                gdrive_folder_id TEXT NOT NULL,
                gdrive_folder_name TEXT,
                final_file_name TEXT,
                gdrive_file_id TEXT,
                gdrive_web_view_link TEXT,
                total_bytes INTEGER NOT NULL DEFAULT 0,
                transferred_bytes INTEGER NOT NULL DEFAULT 0,
                speed_bps INTEGER NOT NULL DEFAULT 0,
                triggered_by TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT
            );
            """
        )

        await self._migrate_to_per_user()

        # Mark interrupted jobs from a prior run as failed so users can retry cleanly
        await self._conn.execute(
            """
            UPDATE jobs
            SET status = 'failed',
                speed_bps = 0,
                error_message = 'Interrupted by server restart — click Retry to run again'
            WHERE status = 'running'
            """
        )
        await self._conn.commit()

    async def _table_columns(self, table: str) -> set[str]:
        cursor = await self.conn.execute(f"PRAGMA table_info({table})")
        rows = await cursor.fetchall()
        return {row["name"] for row in rows}

    async def _migrate_to_per_user(self) -> None:
        # 1. Migrate jobs table if missing user_id
        job_cols = await self._table_columns("jobs")
        if "user_id" not in job_cols:
            await self.conn.execute("ALTER TABLE jobs ADD COLUMN user_id TEXT NOT NULL DEFAULT 'local-user'")
            await self.conn.execute(
                "UPDATE jobs SET user_id = COALESCE(NULLIF(triggered_by, ''), 'local-user')"
            )

        # 2. Migrate oauth_states if missing user_id (states are ephemeral 15-min CSRF tokens)
        state_cols = await self._table_columns("oauth_states")
        if "user_id" not in state_cols:
            await self.conn.execute("DROP TABLE oauth_states")
            await self.conn.execute(
                """
                CREATE TABLE oauth_states (
                    state TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    created_at REAL NOT NULL
                )
                """
            )

        # 3. Migrate legacy single-user oauth_tokens -> per-user (user_id, provider)
        token_cols = await self._table_columns("oauth_tokens")
        if "user_id" not in token_cols:
            # Infer owner from most recent job triggered_by if present
            cursor = await self.conn.execute(
                "SELECT triggered_by FROM jobs WHERE triggered_by IS NOT NULL AND triggered_by != '' ORDER BY created_at DESC LIMIT 1"
            )
            row = await cursor.fetchone()
            default_owner = row["triggered_by"] if row else "local-user"

            await self.conn.execute("ALTER TABLE oauth_tokens RENAME TO oauth_tokens_legacy")
            await self.conn.execute(
                """
                CREATE TABLE oauth_tokens (
                    user_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    expires_at REAL NOT NULL,
                    account_label TEXT,
                    raw_json TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (user_id, provider)
                )
                """
            )
            await self.conn.execute(
                """
                INSERT INTO oauth_tokens (user_id, provider, access_token, refresh_token, expires_at, account_label, raw_json, updated_at)
                SELECT ?, provider, access_token, refresh_token, expires_at, account_label, raw_json, updated_at
                FROM oauth_tokens_legacy
                """,
                (default_owner,),
            )
            await self.conn.execute("DROP TABLE oauth_tokens_legacy")

        await self.conn.commit()

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        assert self._conn is not None, "Database not initialized"
        return self._conn

    # --- OAuth states ---

    async def create_oauth_state(self, state: str, user_id: str, provider: str) -> None:
        cutoff = time.time() - 900  # 15 minutes
        await self.conn.execute("DELETE FROM oauth_states WHERE created_at < ?", (cutoff,))
        await self.conn.execute(
            "INSERT INTO oauth_states (state, user_id, provider, created_at) VALUES (?, ?, ?, ?)",
            (state, user_id, provider, time.time()),
        )
        await self.conn.commit()

    async def consume_oauth_state(self, state: str, user_id: str, provider: str) -> bool:
        cutoff = time.time() - 900
        cursor = await self.conn.execute(
            "SELECT state FROM oauth_states WHERE state = ? AND user_id = ? AND provider = ? AND created_at >= ?",
            (state, user_id, provider, cutoff),
        )
        row = await cursor.fetchone()
        await self.conn.execute("DELETE FROM oauth_states WHERE state = ?", (state,))
        await self.conn.commit()
        return row is not None

    # --- OAuth tokens ---

    async def save_token(
        self,
        user_id: str,
        provider: str,
        access_token: str,
        refresh_token: str | None,
        expires_at: float,
        account_label: str | None = None,
        raw: dict[str, Any] | None = None,
    ) -> None:
        existing = await self.get_token(user_id, provider)
        final_refresh = refresh_token or (existing["refresh_token"] if existing else None)
        final_label = account_label or (existing["account_label"] if existing else None)
        await self.conn.execute(
            """
            INSERT INTO oauth_tokens (user_id, provider, access_token, refresh_token, expires_at, account_label, raw_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id, provider) DO UPDATE SET
                access_token = excluded.access_token,
                refresh_token = excluded.refresh_token,
                expires_at = excluded.expires_at,
                account_label = excluded.account_label,
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            (
                user_id,
                provider,
                access_token,
                final_refresh,
                expires_at,
                final_label,
                json.dumps(raw or {}),
                utc_now_iso(),
            ),
        )
        await self.conn.commit()

    async def get_token(self, user_id: str, provider: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute(
            "SELECT * FROM oauth_tokens WHERE user_id = ? AND provider = ?",
            (user_id, provider),
        )
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_tokens_by_provider(self, provider: str) -> list[dict[str, Any]]:
        cursor = await self.conn.execute(
            "SELECT * FROM oauth_tokens WHERE provider = ?",
            (provider,),
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def delete_token(self, user_id: str, provider: str) -> None:
        await self.conn.execute(
            "DELETE FROM oauth_tokens WHERE user_id = ? AND provider = ?",
            (user_id, provider),
        )
        await self.conn.commit()

    # --- Jobs ---

    async def create_job(self, job: dict[str, Any]) -> dict[str, Any]:
        await self.conn.execute(
            """
            INSERT INTO jobs (
                id, user_id, status, frameio_account_id, frameio_file_id, frameio_file_name,
                frameio_media_type, frameio_view_url, gdrive_folder_id, gdrive_folder_name,
                final_file_name, total_bytes, transferred_bytes, speed_bps, triggered_by,
                error_message, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, ?)
            """,
            (
                job["id"],
                job["user_id"],
                job["status"],
                job["frameio_account_id"],
                job["frameio_file_id"],
                job["frameio_file_name"],
                job.get("frameio_media_type"),
                job.get("frameio_view_url"),
                job["gdrive_folder_id"],
                job.get("gdrive_folder_name"),
                job.get("final_file_name") or job["frameio_file_name"],
                int(job.get("total_bytes") or 0),
                job.get("triggered_by"),
                job["created_at"],
            ),
        )
        await self.conn.commit()
        created = await self.get_job(job["id"])
        assert created is not None
        return created

    async def get_job(self, job_id: str) -> dict[str, Any] | None:
        cursor = await self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        row = await cursor.fetchone()
        return dict(row) if row else None

    async def list_jobs(self, user_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        if user_id is not None:
            cursor = await self.conn.execute(
                "SELECT * FROM jobs WHERE user_id = ? ORDER BY created_at DESC LIMIT ?",
                (user_id, limit),
            )
        else:
            cursor = await self.conn.execute(
                "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def list_queued_job_ids(self) -> list[str]:
        cursor = await self.conn.execute(
            "SELECT id FROM jobs WHERE status = 'queued' ORDER BY created_at ASC"
        )
        rows = await cursor.fetchall()
        return [row["id"] for row in rows]

    async def update_job(self, job_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_job(job_id)
        columns = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [job_id]
        await self.conn.execute(f"UPDATE jobs SET {columns} WHERE id = ?", values)
        await self.conn.commit()
        return await self.get_job(job_id)

    async def delete_job(self, job_id: str) -> bool:
        cursor = await self.conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        await self.conn.commit()
        return cursor.rowcount > 0
