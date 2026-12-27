# Progress

## Current checkpoint
- Repository initialized locally (no remote).
- Build: step 1 in progress (auth script and fake-backed upload path).
- Chosen defaults: permanent failures pause automatic re-uploads and require an explicit retry/cancel; duplicate SHA-256 with different metadata returns 409.

## Done
- `.gitignore`, `.dockerignore`, `.env.example`.
- Server foundations: environment config/validation, persistent fake clock, SQLite schema, atomic chunk storage, error types.
- In-memory/SQLite-backed protocol fakes for YouTube and Telegram, including quota, revoked auth, rejection, upload drops, processing delay, and Telegram failures.
- Real YouTube client draft (direct resumable protocol, `videos.list` through `google-api-python-client`).
- Dependencies are not installed yet except pip in `.venv`.
- No tests exist yet.

## Next
1. Finish real Telegram client.
2. Implement UploadService (validation, dedup, disk reservation, chunk commit, cancel/retry), worker state machine and notification outbox.
3. Implement FastAPI app, auth throttling, fake control routes and process entry point.
4. Finish `scripts/auth.py`, convert the YouTube client draft into the real service path, add first tests and commit step 1.

## Open problems / notes
- Dev environment has Python 3.14.11 (not 3.12/3.15); server runtime tests in Python 3.12 must run in the Podman image. CLI compatibility must be checked on available interpreters.
- `ffmpeg`/`ffprobe`, rofi tools and pytest are not present in the Distrobox environment yet; install test dependencies in `.venv` and use stubbed rofi tools plus generated test fixtures.
- Host Podman is available through `distrobox-host-exec podman`; container work has not started.
- Real Google/Telegram credentials are intentionally absent; live checks belong in `MANUAL_TESTS.md`.
