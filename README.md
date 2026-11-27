# Frame.io → Google Drive Sync

A lightweight, **zero-disk streaming web app** that transfers large video files directly from **Frame.io v4** to **Google Drive** — without downloading anything to your laptop or filling up server storage.

Built for small video teams and self-hosted workflows (designed to run on a small Linux VM behind **Tailscale Serve** or any HTTPS reverse proxy).

---

## Why This Exists

Moving multi-gigabyte video exports from Frame.io to Google Drive usually means downloading huge files locally and re-uploading them over office/home internet. This app bridges the two cloud APIs directly:

```text
Frame.io v4 (pre-signed URL) ──[16 MB aligned chunks in memory]──▶ Google Drive Resumable Upload
```

Nothing is written to disk, memory stays flat, and transfers resume cleanly if a link expires or a transient network hiccup occurs.

---

## Features

- **Zero-Disk Streaming:** Streams directly from Frame.io pre-signed download URLs into Google Drive Resumable Uploads in 16 MB chunks aligned to Drive's 256 KiB granularity.
- **Resilient Transfers:** Automatically refreshes expired Frame.io pre-signed URLs mid-transfer and resumes interrupted uploads without restarting from zero.
- **Hybrid Frame.io Picker:** Browse `Account → Workspace → Project → Folder / Version Stack`, or paste a Frame.io video link directly.
- **Google Drive Browser:** Browse My Drive folders, search, create new destination folders on the fly, or paste a Drive folder URL.
- **Live Transfer Queue:** Real-time Server-Sent Events (SSE) progress bars, transfer speed, ETA, cancel, and retry controls.
- **Duplicate Filename Handling:** Automatically renames colliding files in the target Drive folder (`video.mp4` → `video (1).mp4`).
- **Per-User Attribution & Keepalive:** Supports Tailscale user identity headers for multi-user teams and proactively rotates Adobe IMS refresh tokens every 12 hours so the shared Frame.io connection stays alive.

---

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, `httpx`, `aiosqlite` (SQLite WAL mode)
- **Frontend:** Vanilla HTML, CSS, and JavaScript (no frontend build step)
- **Deployment:** `systemd` + Tailscale Serve (or any reverse proxy with HTTPS)

---

## Quick Start

### 1. Clone & install dependencies

```bash
git clone https://github.com/dealdi/frameio-gdrive-sync.git
cd frameio-gdrive-sync
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. Configure environment variables

Copy the dummy template and fill in your credentials:

```bash
cp .env.example .env
```

Edit `.env` with your `PUBLIC_BASE_URL` and OAuth credentials from both consoles:

- **Adobe Developer Console (Frame.io v4 — OAuth Web App)**
  - Redirect URI: `https://<your-domain>/auth/frameio/callback`
- **Google Cloud Console (Google Drive API — OAuth 2.0 Web Application)**
  - Redirect URI: `https://<your-domain>/auth/google/callback`

### 3. Run locally

```bash
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

### 4. Expose privately with Tailscale Serve (optional)

```bash
sudo tailscale serve --bg 8000
```

To run persistently as a background service, customize [deploy/frameio-gdrive-sync.service](deploy/frameio-gdrive-sync.service) with your username and path, copy it to `/etc/systemd/system/`, and enable it with `systemctl enable --now frameio-gdrive-sync`.

---

## Project Structure

```text
app/
  main.py        # FastAPI routes, SSE stream, and startup lifecycle
  auth.py        # Adobe IMS (Frame.io v4) & Google OAuth + token keepalive
  frameio.py     # Frame.io v4 API client & URL resolver
  gdrive.py      # Google Drive folder browser & Resumable Upload client
  transfer.py    # Zero-disk chunked streaming worker & queue manager
  db.py          # Async SQLite persistence (tokens, jobs, OAuth state)
  config.py      # Environment configuration & chunk alignment
static/          # Single-page UI (HTML/CSS/JS)
deploy/          # Example systemd service template
tests/           # Smoke tests
```

---

## Running Tests

```bash
PYTHONPATH=. .venv/bin/python tests/test_smoke.py
```
