# Progress

## Current checkpoint
- Repository initialized locally (no remote).
- Build steps 1–6 are implemented and passing tests: server (steps 1–4), CLI package (step 5), and rofi/Sway front end plus desktop installer (step 6). Real OAuth/upload checks remain deferred to `MANUAL_TESTS.md` because credentials are absent.
- Next: Docker/Compose/Portainer packaging and least-privilege container tests (step 7), then docs (step 8).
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
- CLI package (`cli/`, installable with pipx): `yt-up FILE` prompts for name (required, ≤100, no `<`/`>`), optional description, privacy with no default, and a hidden secret; checks `/auth/check` before reading/sending any file data; hashes locally and sends 8 MiB chunks; resumes from the server-reported offset after partial sends, lost responses (409 resync), and hash-mismatch resets; never persists the secret or accepts it as an option; prints `Safe to close your laptop.` only after the server reports the complete file verified; `yt-up config` stores only the server URL (mode 0600); `yt-up status`, `retry`, `cancel` show/control server jobs.
- Rofi front end (`upload-vid`, entry point `yt_uploader_cli.rofi:main`): reads `text/uri-list` (percent-decoded `file://` URIs) or plain paths from `wl-paste`; validates the file with `ffprobe` (requires a video stream); prompts via `rofi -dmenu` for name/description/privacy (no default) and via `rofi -dmenu -password` for the secret; Esc cancels silently with exit 130; runs the shared upload engine in-process so the secret stays in memory only; keeps one `notify-send` notification updated with `--print-id`/`--replace-id`; `upload-vid --install-desktop` / `scripts/install-desktop.sh` writes `~/.local/share/applications/upload-vid.desktop` with an absolute `Exec=` path and `Terminal=false`.
- 127 tests passing on Python 3.14.11:
  - config/auth-script validation;
  - API happy path, wrong hash/reset, wrong secret and throttling, invalid privacy/title/size, duplicate/idempotent submit, metadata conflicts, resume after restart, oversized/wrong-offset chunks, disk reservations;
  - quota queueing/reset, dropped chunk resume, restart mid-upload, processing delay, Telegram failure keeping the file;
  - revoked-token and rejected-video action handling, restart recovery, seven-day issue alerts, cancel/replace, no duplicate uploads;
  - mocked real YouTube resumable protocol and Telegram error redaction;
  - CLI config URL validation/permissions, title/description/privacy validation, secret handling (env or `getpass`, never argv), secret checked before file read, corrupt-transfer reset limit, partial-offset resume, lost PATCH response recovery, interactive CLI prompts/prompt loops, wrong-secret no-data test, status/retry/cancel commands;
  - rofi front end with `wl-paste`/`ffprobe`/`rofi`/`notify-send` stubs: URI-list decoding, plain path, invalid title/privacy re-prompt, Esc cancellation at every prompt, ffprobe rejection, missing clipboard file, wrong secret sending no data, metadata conflict, single-notification replacement, secret absent from logs/notifications, desktop installer absolute Exec and `Terminal=false`.

## Next
1. Dockerfile (production + test targets), Compose/Portainer stack, pinned requirement sets, container least-privilege checks, containerized unit/E2E run, real CLI↔HTTP E2E.
2. README and `MANUAL_TESTS.md`; final full test run and commits.

## Open problems / notes
- Dev environment has Python 3.14.11 only (not 3.12/3.15). Server runtime must be verified in a Python 3.12 Podman image; CLI must avoid 3.14-only features and should be smoke-tested on host Python 3.15 if available.
- `ffmpeg`/`ffprobe`, rofi tools are not present in the Distrobox environment; rofi tools are stubbed for tests and checked manually on Sway. Generate tiny video fixtures in the test container (or host) once ffmpeg is available for the real CLI↔HTTP E2E.
- Host Podman is reachable via `distrobox-host-exec podman`; container work has not started.
- Real Google/Telegram credentials are intentionally absent; live checks belong in `MANUAL_TESTS.md`.
- Fake `upload_chunk` stores byte counts only, not content; SHA verification is done by the real server code over real received files, so hash tests remain meaningful.
