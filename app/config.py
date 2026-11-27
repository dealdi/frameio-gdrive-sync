from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Request

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

DRIVE_CHUNK_GRANULARITY = 256 * 1024  # Google Drive requires multiples of 256 KiB


def _align_chunk_size(mb: int) -> int:
    raw = max(1, mb) * 1024 * 1024
    return (raw // DRIVE_CHUNK_GRANULARITY) * DRIVE_CHUNK_GRANULARITY


@dataclass(frozen=True)
class Settings:
    public_base_url: str
    host: str
    port: int
    frameio_client_id: str
    frameio_client_secret: str
    google_client_id: str
    google_client_secret: str
    max_concurrent_transfers: int
    chunk_size_bytes: int
    db_path: Path

    @property
    def frameio_configured(self) -> bool:
        return bool(self.frameio_client_id and self.frameio_client_secret)

    @property
    def google_configured(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)


def load_settings() -> Settings:
    load_dotenv(BASE_DIR / ".env", override=True)
    db_rel = os.getenv("DB_PATH", "data/sync.db")
    db_path = Path(db_rel)
    if not db_path.is_absolute():
        db_path = BASE_DIR / db_path

    return Settings(
        public_base_url=os.getenv("PUBLIC_BASE_URL", "").strip().rstrip("/"),
        host=os.getenv("HOST", "127.0.0.1").strip(),
        port=int(os.getenv("PORT", "8000")),
        frameio_client_id=os.getenv("FRAMEIO_CLIENT_ID", "").strip(),
        frameio_client_secret=os.getenv("FRAMEIO_CLIENT_SECRET", "").strip(),
        google_client_id=os.getenv("GOOGLE_CLIENT_ID", "").strip(),
        google_client_secret=os.getenv("GOOGLE_CLIENT_SECRET", "").strip(),
        max_concurrent_transfers=max(1, int(os.getenv("MAX_CONCURRENT_TRANSFERS", "2"))),
        chunk_size_bytes=_align_chunk_size(int(os.getenv("CHUNK_SIZE_MB", "16"))),
        db_path=db_path,
    )


settings = load_settings()


def get_base_url(request: Request) -> str:
    if settings.public_base_url:
        return settings.public_base_url
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}".rstrip("/")
