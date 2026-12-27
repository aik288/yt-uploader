# yt-uploader

A personal YouTube uploader for videos that are too large or too slow to upload
from a laptop directly.

```
laptop: yt-up FILE / upload-vid        server: Docker container on Tailscale
        │                              ┌───────────────────────────────────┐
        └──── HTTP over Tailscale ────▶│ FastAPI :8765, bound to BIND_ADDR │
                                       │ SQLite queue + one worker         │
                                       │ SHA-256 check, resumable upload   │
                                       └───────────────┬───────────────────┘
                                                       │ HTTPS
                                         YouTube Data API / Telegram Bot API
```

The laptop hashes the video, checks the server secret, and sends it in 8 MiB
chunks. The server persists the queue and YouTube resumable-upload session in
SQLite, survives restarts, verifies the received SHA-256 before queueing, and
keeps the file until YouTube reports it `processed` and the final Telegram
notification has been accepted. It only uploads as `private` or `unlisted` and
never deletes a YouTube video.

## Requirements

### Server

- Linux host with Docker (or Portainer) and Tailscale.
- Outbound HTTPS access to Google APIs and `api.telegram.org`.
- A Google OAuth desktop client with the YouTube Data API v3 enabled.
- A Telegram bot and a chat ID that has started a conversation with the bot.
- A host data directory at `/mnt/data/yt-uploader` (bind-mounted as `/data`).

### Laptop

- Python 3.12 or newer (the CLI is written to also work on Python 3.15) and
  [pipx](https://pipx.pypa.io/) for `yt-up` / `upload-vid`.
- For the rofi desktop launcher only: a Wayland compositor such as Sway,
  `ffmpeg`/`ffprobe`, `rofi`, `wl-clipboard` (`wl-paste`), and `libnotify`
  (`notify-send`). Package names vary by distribution.

The server does not terminate TLS itself; it is intended to be reached only
through the private Tailscale network. Do not expose port 8765 on a public
interface.

## 1. Server setup

### Google OAuth credentials

1. In the Google Cloud console, enable **YouTube Data API v3** and configure
   an OAuth consent screen for the Google account/channel that will receive the
   uploads.
2. Create an OAuth client ID of type **Desktop app**.
3. From a machine with a browser, run the one-shot helper:

   ```sh
   python3 scripts/auth.py
   ```

   It asks for the desktop client ID and client secret (hidden), opens Google's
   consent page using a temporary `127.0.0.1` loopback listener and PKCE, and
   prints `YOUTUBE_REFRESH_TOKEN=...`. It requests only:

   - `https://www.googleapis.com/auth/youtube.upload`
   - `https://www.googleapis.com/auth/youtube.readonly`

   The helper writes no files. If Google does not return a refresh token, revoke
   the app's previous access in your Google Account permissions and run it
   again. If the OAuth app is in Testing mode, Google may expire refresh tokens;
   rerun the helper and replace the token if authorization later fails.

### Telegram bot

1. Create a bot with BotFather and send it a message (for example `/start`)
   from the Telegram account that should receive notifications.
2. Obtain the bot token and the chat ID (`getUpdates` on the Bot API is one way
   to find the chat ID). The app only calls the plain HTTPS `sendMessage`
   endpoint.

### Tailscale and the data directory

Install Tailscale on the server and laptop, log both into the same tailnet, and
note the server's Tailscale IPv4 address:

```sh
tailscale ip -4
```

Prepare the host bind directory so container UID `10001` can write to it. The
Compose file uses the `:Z` volume option to give the directory a private SELinux
label on enforcing hosts:

```sh
sudo install -d -o 10001 -g 10001 -m 0700 /mnt/data/yt-uploader
```

### Build the production image

Portainer Git stacks and Docker Compose build the production image from this
repository using the `build:` section in `docker-compose.yml`. The service has
`pull_policy: build`, so Compose builds the local `yt-uploader` image from the
cloned checkout instead of trying to pull it from a registry.

A manual build is also supported from a checkout:

```sh
docker build -t yt-uploader .
```

The production image:

- is based on a digest-pinned `python:3.12-slim-bookworm` image;
- installs only the pinned runtime dependencies from `server/requirements.txt`;
- copies only the server package and `healthcheck.py`;
- embeds no credentials and never copies `.env`;
- runs as UID/GID `10001` with a healthcheck on port 8765.

Rebuild/redeploy after pulling or making server changes so the container uses
the new image. Portainer Git/GitOps updates run Compose again with
`pull_policy: build`, which rebuilds the image from the updated checkout; with
Docker Compose directly, run `docker compose up -d` again (or `docker compose
build` first).

### Configure the Portainer / Compose stack

`.env.example` lists all stack variables and defaults. For a local
`docker compose` deployment, copy it to `.env` (mode `0600`) and fill in the
values. For Portainer, enter the same names and values in the stack's
environment-variable UI. Compose reads `.env` only to substitute `${VAR}`
references; the file is not referenced by `env_file`, is not mounted into the
container, and is ignored by git, Docker builds, and the application.

At minimum set:

| Variable | Meaning |
| --- | --- |
| `BIND_ADDR` | Server **Tailscale IP** to publish port 8765 on. Required; never `0.0.0.0` or `::`. |
| `UPLOAD_SECRET` | Shared laptop/server secret. At least 16 characters, no newlines. |
| `YOUTUBE_CLIENT_ID` | Desktop OAuth client ID. |
| `YOUTUBE_CLIENT_SECRET` | Desktop OAuth client secret. |
| `YOUTUBE_REFRESH_TOKEN` | Refresh token printed by `scripts/auth.py`. |
| `TELEGRAM_BOT_TOKEN` | BotFather token. |
| `TELEGRAM_CHAT_ID` | Chat that receives progress and issue messages. |

In Portainer, deploy `docker-compose.yml` as a Git repository stack (Compose
path `docker-compose.yml`) and set those variables in the stack environment.
The stack builds the image from the repository on deployment and redeployment.
Leave the GitOps **Re-pull image** option off: `pull_policy: build` tells
Compose to build `yt-uploader` from the cloned repository rather than pulling it
from a registry. With Docker Compose directly:

```sh
docker compose up -d
```

The Compose file builds the local `yt-uploader` image from `.` with the
`Dockerfile`, and contains no `env_file:`, named volumes, or host `.env` mount.
It publishes only `${BIND_ADDR}:8765:8765`. Inside the container the service
listens on `0.0.0.0:8765` so Docker can forward from the host's Tailscale
address; the host binding is never a wildcard.

The container runs with least privilege: UID/GID `10001:10001`, read-only root
filesystem, `cap_drop: [ALL]`, `no-new-privileges`, non-privileged mode, a small
`/tmp` tmpfs mounted `rw,noexec,nosuid,nodev`, memory/CPU/PID limits, and only
`/data` as a persistent writable bind mount.

Optional settings (defaults shown):

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAX_SIZE_GB` | `50` | Maximum accepted video size. |
| `MIN_FREE_GB` | `5` | Free-space reserve checked when creating an upload, including reserved bytes of in-progress uploads. |
| `RETRY_BASE_SECONDS` | `30` | Base delay for exponential retries. |
| `RETRY_INTERVAL_SECONDS` | `86400` | Retry cap and repeat interval for ongoing issue alerts. Must be at least `RETRY_BASE_SECONDS`. |
| `FAILURE_WARNING_SECONDS` | `604800` | Time a job must stay failed before issue alerts begin (seven days by default). |
| `PROCESSING_POLL_SECONDS` | `30` | Initial delay between YouTube processing checks. |
| `PROCESSING_MAX_POLL_SECONDS` | `600` | Maximum delay between processing checks. |
| `AUTH_MAX_FAILURES` | `5` | Failed authentications allowed per client IP in the window. |
| `AUTH_WINDOW_SECONDS` | `900` | Failed-auth counting window. |
| `AUTH_BLOCK_SECONDS` | `900` | Block duration after too many failures. |
| `FAKE_SERVICES` | `false` | Use local protocol fakes instead of YouTube and Telegram. |
| `DATA_DIR` | `/data` | Absolute data directory inside the container. `/data` is the bind mount. |

`LISTEN_HOST`, `LISTEN_PORT`, and `PORT` are set by the image/Compose file for
the container-internal listener and healthcheck; they normally do not need to
be changed. `FAKE_START_EPOCH` exists only for fake-clock tests.

When replacing credentials, update the stack environment and recreate the
container. On startup, jobs paused only by YouTube authorization failures are
automatically made eligible to resume; other action-required failures still
require `yt-up retry <id>`.

## 2. Laptop CLI (`yt-up`)

Install the client with pipx from this repository:

```sh
pipx install ./cli
# Or select Python 3.15 explicitly if that is the interpreter you use:
# pipx install --python /path/to/python3.15 ./cli
```

The package installs two commands: `yt-up` and `upload-vid` (rofi front end).
Ensure `pipx ensurepath` has been run or the pipx bin directory is on `PATH`.
After changing the client source, reinstall with `pipx reinstall
yt-uploader-cli`.

Configure the server URL once:

```sh
yt-up config http://<tailscale-ip-or-magicdns-name>:8765
```

`yt-up config` validates the URL and stores only `{"server_url": ...}` in
`$XDG_CONFIG_HOME/yt-uploader/config.json` (default
`~/.config/yt-uploader/config.json`) with mode `0600` in a `0700` directory.
`YT_UPLOAD_URL` overrides the saved URL for one invocation.

Upload a video:

```sh
yt-up /path/to/video.mp4
# Optional non-interactive metadata flags:
yt-up /path/to/video.mp4 --title "Name" --description "Details" --privacy private
```

Without flags, `yt-up` prompts for:

1. **Name** — required, at most 100 characters, no `<` or `>`; invalid answers
   are asked again.
2. **Description** — optional, at most 5000 characters.
3. **Privacy** — `private` or `unlisted`; there is no default, and an empty or
   invalid answer is asked again.
4. **Upload secret** — read hidden with `getpass`. Alternatively set
   `YT_UPLOAD_SECRET` in the environment for automation. The secret is never
   saved and is never accepted as a command-line argument.

Before reading or sending any file data, the client checks the secret against
the server. It then hashes the file locally and uploads 8 MiB chunks, resuming
from the server's confirmed offset if the transfer is interrupted or a response
is lost. The server hashes the received file before queueing it; if the hash
does not match, it discards the bytes, resets the job to offset 0, and the client
resends (bounded retries, then exits with an error).

`Safe to close your laptop.` is printed only after the server reports that the
complete file was received and hash-verified. The server then continues the
upload, processing verification, and Telegram notification on its own. Because
the server file is already verified, closing the laptop or stopping the CLI
does not stop the upload.

Other commands:

```sh
yt-up status          # recent jobs, status, percent, title, URL/action-needed text
yt-up retry <id>      # make a retry_wait/action-required job due again
yt-up cancel <id>     # remove the server copy and mark the job cancelled
```

Job states are `receiving`, `queued`, `uploading`, `verifying`, `retry_wait`,
`done`, and `cancelled`. `yt-up status` also shows `action_required: true` with
the error for failures that need attention. Exit codes are `0` for normal
completion, `2` when a job is already in an action-required state at the final
check, `1` for errors/conflicts/rejections, and `130` when interrupted.

Duplicate handling is based on SHA-256:

- The same file hash with identical title, description, and privacy attaches to
  the existing non-cancelled job (resuming it instead of uploading twice).
- The same file hash with different metadata returns a conflict and exits 1.
- A cancelled file can be submitted again.

Server-side lifecycle:

- **Transient** YouTube/network errors retry automatically with exponential
  backoff capped at `RETRY_INTERVAL_SECONDS`. The server file is retained.
- **Quota exhaustion** leaves the job `queued` (or `verifying` while checking
  processing) until the next quota reset and sends a Telegram notice.
- **Action-required** failures (revoked authorization, rejected/permanent
  YouTube errors, an expired resumable session that needs confirmation) stop
  automatic retries, keep the file, name the needed action in the first
  Telegram/status message, and repeat issue alerts after
  `FAILURE_WARNING_SECONDS` at `RETRY_INTERVAL_SECONDS` intervals. After fixing
  the cause, use `yt-up retry <id>`; an auth failure also resumes
  automatically when the container restarts with replaced credentials.
- **Cancel** removes the server's local copy and pending notifications. It does
  not delete a video that was already uploaded to YouTube; completed jobs
  cannot be cancelled.
- **Done** happens only after `videos.list` reports `processed` (with the
  expected privacy) and Telegram has accepted the final message. Only then is
  the server copy deleted. If Telegram is unavailable, the file and job remain
  until delivery succeeds.

## 3. Rofi desktop launcher (`upload-vid`)

Requirements on the laptop: `yt-up config` already set, plus `ffprobe`,
`rofi`, `wl-paste`, and `notify-send`.

Install the launcher entry:

```sh
upload-vid --install-desktop
# or, from the repository:
scripts/install-desktop.sh
```

This writes `$XDG_DATA_HOME/applications/upload-vid.desktop` (default
`~/.local/share/applications/upload-vid.desktop`) with `Terminal=false` and an
absolute `Exec=` path to the installed `upload-vid`. Re-run the installer if
pipx moves or reinstalls the executable.

To upload:

1. Copy either a local video path or a `text/uri-list` copied from a file
   manager to the Wayland clipboard (`wl-copy`).
2. Start **Upload Video** from the Sway launcher/drun menu (or run `upload-vid`).
3. The front end validates the clipboard path with `ffprobe` (it must contain a
   video stream), then collects name, optional description, privacy (no
   default), and the upload secret through rofi `-dmenu` / `-password`.
4. Pressing Esc at any prompt cancels silently (exit 130). Invalid prompts are
   shown again. Failures and progress appear in one `notify-send` notification
   that is updated in place (`--print-id` / `--replace-id`).

The rofi front end uses the same upload engine as `yt-up` in the same process.
The secret is kept in memory only; it is not written to disk, logs, command
lines, or notifications. `upload-vid` always prompts for the secret with rofi
(including when `YT_UPLOAD_SECRET` is set).

## 4. Fake mode (no Google or Telegram credentials)

Set `FAKE_SERVICES=true` (the default is `false`). Only `UPLOAD_SECRET` is
required in this mode; the YouTube and Telegram variables may be blank. Startup
logs a warning:

```
FAKE_SERVICES=true: using local YouTube and Telegram fakes; no real uploads or messages will be sent
```

In fake mode, no real YouTube or Telegram client is constructed and no external
requests are made. It never touches or deletes real YouTube videos. The same
API, queue, worker, CLI, rofi front end, and deletion-after-notification logic
run against protocol-level fakes persisted in the same SQLite database. Fake
uploads create fake videos, fake Telegram messages, and a persistent fake clock;
the server still deletes its local copy when the fake job finishes.

Fake-only authenticated control routes are available only while fake mode is
active:

| Route | Body | Effect |
| --- | --- | --- |
| `GET /fake/state` | — | Fake videos, messages, calls, sessions, controls, and clock. |
| `POST /fake/config` | `{"quota_failures": 1, "drop_upload_chunks": 1, ...}` | Set any non-negative integer controls: `drop_upload_chunks`, `quota_failures`, `revoked`, `process_polls`, `reject_videos`, `telegram_failures`, `session_expired`. |
| `POST /fake/advance` | `{"seconds": 86400}` | Advance the persistent fake clock and wake the worker. |
| `POST /fake/reset` | — | Clear fake service state (not upload jobs). |

All routes, including `/fake/*`, require `Authorization: Bearer $UPLOAD_SECRET`.
The fake clock starts at `FAKE_START_EPOCH` (default `1700000000`) and does not
move by itself, so advance it to trigger scheduled retries, quota resets,
processing polls (`process_polls`), or issue-alert intervals:

```sh
BASE="http://<server>:8765"
AUTH="Authorization: Bearer $UPLOAD_SECRET"

curl -fsS -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"quota_failures": 1, "process_polls": 1}' "$BASE/fake/config"
curl -fsS -H "$AUTH" "$BASE/fake/state"
curl -fsS -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"seconds": 86400}' "$BASE/fake/advance"
```

Use fake mode for local development, the automated tests, and dry runs of every
flow. When moving to real uploads, set `FAKE_SERVICES=false` and provide all six
YouTube/Telegram values, then recreate the container. Do not point a production
stack with live jobs at a different data directory or delete its database.

## 5. API overview

All endpoints require `Authorization: Bearer <UPLOAD_SECRET>`; failed
authentications are rate-limited per client IP with `401`/`429` and
`Retry-After`. OpenAPI/docs routes are disabled, and proxy headers are not
trusted.

| Method and path | Purpose |
| --- | --- |
| `GET /auth/check` | Secret check (`204`), used before sending file data. |
| `GET /healthz` | Authenticated worker health check. |
| `POST /uploads` | Create or attach to a job from filename, size, SHA-256, title, description, privacy. |
| `PATCH /uploads/{id}?offset=N` | Send one chunk (1 byte to 8 MiB; `Content-Length` required). A wrong offset returns `409` with the committed offset to resync. |
| `GET /uploads?limit=N` | List recent jobs. |
| `GET /uploads/{id}` | Job status, including `offset`, `privacy`, `error`, `action_required`, URL. Server session details are not exposed. |
| `POST /uploads/{id}/retry` | Resume a job waiting in `retry_wait`. |
| `POST /uploads/{id}/cancel` | Remove the server copy and cancel a non-done job. |
| `/fake/*` | Only present when `FAKE_SERVICES=true`. |

Storage paths use generated UUIDs, never client-supplied filenames. The server
checks `MAX_SIZE_GB`, privacy metadata, and free space including other
in-progress reservations before accepting a job.

## 6. Security and testing notes

- Secrets are read only from process environment variables on the server. The
  app does not read `.env`; Compose passes stack variables explicitly. The app
  does not log the upload secret or upstream credentials/tokens.
- The API uses constant-time secret comparison, failed-auth throttling, disabled
  docs, no trusted proxy headers, and an authenticated healthcheck.
- The production image and Compose settings are covered by static and
  in-container checks. To verify from a development checkout with Podman:

  ```sh
  scripts/verify-container.sh
  # Use Podman directly instead of distrobox-host-exec:
  PODMAN_CMD=podman scripts/verify-container.sh
  ```

  The script only creates/removes `yt-uploader*` images/containers. It builds
  the test and production images, runs the full suite in a hardened test
  container, then starts a temporary hardened production container with a
  bind-mounted temporary data directory to verify health, UID/GID, read-only
  root, capability/no-new-privileges state, tmpfs options, write permissions,
  auth rejection, log/argv secret absence, and persistence under the bind mount.

- Run the host test suite from a checkout:

  ```sh
  python3 -m venv .venv
  .venv/bin/pip install -r server/requirements.txt -r server/requirements-test.txt -e cli
  .venv/bin/pytest
  ```

  On the host, container-runtime and real-ffmpeg tests skip when their
  prerequisites are absent. The container test image includes ffmpeg and runs
  them (including real generated-video CLI and rofi/ffprobe E2E tests).

- Live-credential and on-device checks are intentionally separate from the
  automated suite because no Google/Telegram credentials are committed or
  required for tests. Follow [MANUAL_TESTS.md](MANUAL_TESTS.md) before using a
  real channel.

### Data and backups

The server keeps everything under `/mnt/data/yt-uploader` in the container as
SQLite (`yt-uploader.sqlite3` with WAL), `videos/` (pending jobs only), and
`tmp/` (transient chunks). Back up the data directory with the container
stopped, or use SQLite's online backup mechanism for the database, so the
database and any pending files stay consistent. After a successful job, only
metadata remains in the database; the pending video file is deleted.

### Project layout

- `server/yt_uploader_server/` — FastAPI app, service/validation, SQLite queue,
  worker, real/fake YouTube and Telegram clients.
- `server/healthcheck.py` — authenticated container healthcheck.
- `cli/yt_uploader_cli/` — `yt-up` CLI, shared upload engine, rofi front end,
  config and desktop installer.
- `scripts/auth.py` — one-shot local Google OAuth helper.
- `scripts/install-desktop.sh` — desktop-entry installer wrapper.
- `scripts/verify-container.sh` — hardened container build/test/smoke verifier.
- `Dockerfile`, `docker-compose.yml`, `.env.example` — container and stack
  configuration.
- `tests/` — unit, integration, rofi-stub, real-ffmpeg E2E, and container tests.
- `MANUAL_TESTS.md` — live service and laptop UI checklist.
