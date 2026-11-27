from __future__ import annotations

import asyncio
import sqlite3
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import _align_chunk_size
from app.db import Database
from app.frameio import FrameioClient
from app.gdrive import GDriveClient
from app.main import app


def test_chunk_alignment():
    assert _align_chunk_size(16) == 16 * 1024 * 1024
    assert _align_chunk_size(16) % (256 * 1024) == 0


def test_frameio_url_parsing():
    fid = "93e4079d-0a8a-4bf3-96cd-e6a03c465e5e"
    assert (
        FrameioClient.extract_file_id(
            f"https://next.frame.io/project/11111111-2222-3333-4444-555555555555/view/{fid}"
        )
        == fid
    )
    assert FrameioClient.extract_file_id(fid) == fid


def test_gdrive_url_parsing():
    assert GDriveClient.parse_folder_url_or_id("root") == "root"
    assert (
        GDriveClient.parse_folder_url_or_id("https://drive.google.com/drive/u/0/folders/1AbCdEfGhIjKlMnOpQrStUv")
        == "1AbCdEfGhIjKlMnOpQrStUv"
    )
    assert GDriveClient.parse_folder_url_or_id("1AbCdEfGhIjKlMnOpQrStUv") == "1AbCdEfGhIjKlMnOpQrStUv"


def test_db_per_user_isolation_and_migration():
    async def _run():
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "legacy.db"
            # Seed a legacy single-user DB
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE oauth_tokens (
                    provider TEXT PRIMARY KEY,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    expires_at REAL NOT NULL,
                    account_label TEXT,
                    raw_json TEXT,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE oauth_states (
                    state TEXT PRIMARY KEY,
                    provider TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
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
                INSERT INTO oauth_tokens VALUES ('google', 'tok_alice', 'ref_alice', 9999999999, 'alice@gmail.com', '{}', '2026-01-01');
                INSERT INTO jobs (id, status, frameio_account_id, frameio_file_id, frameio_file_name, gdrive_folder_id, triggered_by, created_at)
                VALUES ('j1', 'completed', 'acc1', 'f1', 'a.mp4', 'root', 'alice@tailnet', '2026-01-01');
                """
            )
            conn.commit()
            conn.close()

            db = Database(db_path)
            await db.init()

            # Legacy token migrated to alice@tailnet
            alice_tok = await db.get_token("alice@tailnet", "google")
            assert alice_tok is not None and alice_tok["access_token"] == "tok_alice"

            # Bob has no token yet
            assert await db.get_token("bob@tailnet", "google") is None

            # Bob saves his own token; Alice's stays intact
            await db.save_token("bob@tailnet", "google", "tok_bob", "ref_bob", 9999999999.0, "bob@gmail.com")
            assert (await db.get_token("alice@tailnet", "google"))["account_label"] == "alice@gmail.com"
            assert (await db.get_token("bob@tailnet", "google"))["account_label"] == "bob@gmail.com"

            # Jobs are isolated per user
            assert len(await db.list_jobs(user_id="alice@tailnet")) == 1
            assert len(await db.list_jobs(user_id="bob@tailnet")) == 0

            # OAuth state enforces user_id match
            await db.create_oauth_state("st1", "alice@tailnet", "google")
            assert await db.consume_oauth_state("st1", "bob@tailnet", "google") is False

            await db.close()

    asyncio.run(_run())


def test_app_endpoints_per_user():
    with TestClient(app) as client:
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}

        r2 = client.get("/")
        assert r2.status_code == 200
        assert "Frame.io" in r2.text

        # Distinct Tailscale users get isolated auth status & job lists
        r_a = client.get("/api/auth/status", headers={"Tailscale-User-Login": "user-a@example.com"})
        assert r_a.status_code == 200
        assert r_a.json()["user"] == "user-a@example.com"
        assert r_a.json()["frameio"]["connected"] is False

        r_b = client.get("/api/auth/status", headers={"Tailscale-User-Login": "user-b@example.com"})
        assert r_b.status_code == 200
        assert r_b.json()["user"] == "user-b@example.com"
        assert r_b.json()["google"]["connected"] is False

        r_jobs = client.get("/api/jobs", headers={"Tailscale-User-Login": "user-b@example.com"})
        assert r_jobs.status_code == 200
        assert r_jobs.json()["jobs"] == []


if __name__ == "__main__":
    test_chunk_alignment()
    test_frameio_url_parsing()
    test_gdrive_url_parsing()
    test_db_per_user_isolation_and_migration()
    test_app_endpoints_per_user()
    print("ALL SMOKE TESTS PASSED")
