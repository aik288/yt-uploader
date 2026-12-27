# Progress

## Current checkpoint
- Repository initialized locally (no remote).
- Build steps 1–4 are implemented on the server side and passing fake-backed tests, except that the real OAuth/upload check is deferred to `MANUAL_TESTS.md` because credentials are absent.
- Next: CLI package (step 5), then rofi front end (step 6), Docker/Compose/least-privilege tests (step 7), docs (step 8).
- Chosen defaults: permanent failures pause automatic re-uploads and require an explicit retry/cancel; duplicate SHA-256 with different metadata returns 409.

## Done
- Project config, `.gitignore`, `.dockerignore`, `.env.example`, `pytest.ini`.
- Server config validation, persistent fake clock, SQLite schema, atomic chunk storage, error types.
- Fake YouTube/Telegram protocol services with control endpoints for quota, revoked auth, rejection, chunk drops, processing delay, session expiry, and Telegram failures.
- Real YouTube client: direct resumable protocol (persisted session/offset, `videos.list` through `google-api-python-client`, two scopes, `selfDeclaredMadeForKids: false`) and real Telegram sender.
- `scripts/auth.py`: stdlib loopback OAuth with PKCE, prompts client ID/secret, prints refresh token, writes no files.
- Upload service: validation, metadata-aware dedup, disk reservations, exact-offset chunk commits, auth failing-attempt throttling, cancel/retry, startup recovery.
- Worker: durable state machine (`receiving → queued → uploading → verifying → done` plus `retry_wait`), server-side SHA-256 check, resumable YouTube retries, processing polls, quota queueing, action-required pauses, seven-day issue alerts, persistent ordered Telegram outbox, delete-after-Telegram-delivery finalization.
- FastAPI app: all routes authenticated, generated docs disabled, streaming chunk upload with temp files, fake-only control routes, authenticated container health check, process entry point.
- 78 tests passing on Python 3.14.11:
  - config/auth-script validation;
  - API happy path, wrong hash/reset, wrong secret and throttling, invalid privacy/title/size, duplicate/idempotent submit, metadata conflicts, resume after restart, oversized/wrong-offset chunks, disk reservations;
  - quota queueing/reset, dropped chunk resume, restart mid-upload, processing delay, Telegram failure keeping the file;
  - revoked-token and rejected-video action handling, restart recovery, seven-day issue alerts, cancel/replace, no duplicate uploads;
  - mocked real YouTube resumable protocol and Telegram error redaction.

## Next
1. CLI package: config, upload engine, Typer commands, progress UI; tests for resume/retry/no persisted secret.
2. Rofi front end, clipboard/URI handling, ffprobe check, rofi prompts, one-notification updates, `.desktop` installer; stubbed-tool tests.
3. Dockerfile (production + test targets), Compose/Portainer stack, pinned requirement sets, container least-privilege checks, containerized unit/E2E run, real CLI↔HTTP E2E.
4. README and `MANUAL_TESTS.md`; final full test run and commits.

## Open problems / notes
- Dev environment has Python 3.14.11 only (not 3.12/3.15). Server runtime must be verified in a Python 3.12 Podman image; CLI must avoid 3.14-only features and should be smoke-tested on host Python 3.15 if available.
- `ffmpeg`/`ffprobe`, rofi tools and pytest are not present in the Distrobox environment yet. Generate tiny video fixtures once ffmpeg is available (host or container); rofi tools will be stubbed for tests and checked manually on Sway.
- Host Podman is reachable via `distrobox-host-exec podman`; container work has not started.
- Real Google/Telegram credentials are intentionally absent; live checks belong in `MANUAL_TESTS.md`.
- Fake `upload_chunk` stores byte counts only, not content; SHA verification is done by the real server code over real received files, so hash tests remain meaningful.
