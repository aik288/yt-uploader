# Manual tests

The automated suite uses protocol-level fake YouTube and Telegram services and
runs without any real credentials. These checklists cover the parts that
require real Google/Telegram accounts, a real Sway/rofi desktop, or explicit
server inspection.

Use a test YouTube channel and a disposable test stack first. Do not paste real
secrets into shell history, files committed to git, or issue reports. Prefer
the hidden CLI prompt for the upload secret; when a shell variable is needed,
read it without echo (`read -rs VAR`) and `unset` it afterward.

Record date, result, and notes for each section.

## 0. Preconditions

- [ ] Automated suite passes on the development checkout and in the hardened
  container (`scripts/verify-container.sh` with `PODMAN_CMD=podman` where
  applicable).
- [ ] You have a Google account/channel for testing, a Telegram bot/chat, and a
  server with Docker/Portainer and Tailscale.
- [ ] You know how to clean up test videos in YouTube Studio. `yt-uploader`
  itself never deletes YouTube videos or revokes Google grants.
- [ ] Before any live upload, verify the production data directory is empty or
  backed up. Never test fake mode by changing `FAKE_SERVICES` on a stack that
  has live jobs you care about.

## 1. Google OAuth helper (`scripts/auth.py`)

- [ ] In Google Cloud, enable YouTube Data API v3, configure the OAuth consent
  screen, and create an OAuth client of type **Desktop app**.
- [ ] On a machine with a browser, run `python3 scripts/auth.py`.
- [ ] It prompts for the client ID and a hidden client secret, opens the
  consent URL (or prints it to open manually), and listens only on
  `127.0.0.1:<ephemeral-port>`.
- [ ] The consent screen requests only `youtube.upload` and
  `youtube.readonly`. If a different scope is shown or granted, cancel/revoke
  and fix the OAuth client/project configuration.
- [ ] Consent succeeds and the terminal prints `YOUTUBE_REFRESH_TOKEN=...`.
- [ ] No file was created by the script. Select the right channel/brand account
  during consent.
- [ ] Negative checks: blank client ID/secret exits non-zero without opening a
  browser; cancelling the browser flow eventually exits non-zero; a callback
  with a mismatched `state` is rejected (callback URL can be replayed manually
  if needed).
- [ ] If no refresh token is printed, revoke the app in Google Account
  permissions and rerun, or note whether the OAuth app is in Testing mode and
  refresh-token expiry must be handled later.

## 2. Telegram bot

- [ ] Create a bot with BotFather and send it a message (`/start`) from the
  receiving Telegram account.
- [ ] Confirm the bot token and chat ID work with a direct `sendMessage` call
  (or simply wait for the fake/first real upload notification). Do not keep the
  token in shell history or a committed file.
- [ ] Confirm messages arrive from the expected bot in the expected chat.

## 3. Server deployment, Tailscale binding, and hardening

On the server:

- [ ] `sudo install -d -o 10001 -g 10001 -m 0700 /mnt/data/yt-uploader`
  (choose a disposable/backed-up directory for tests if appropriate).
- [ ] Deploy the stack from the Git repository in Portainer (Compose path
  `docker-compose.yml`), or run `docker compose up -d` / `docker build -t
  yt-uploader .` manually. The Compose `build:` + `pull_policy: build` must
  build the production image from the checkout without any credentials supplied
  as build arguments, and no `.env` may be copied into the context/image. Leave
  Portainer's GitOps **Re-pull image** option off.
- [ ] Enter `UPLOAD_SECRET`, `BIND_ADDR` (the server's Tailscale IP, not
  `0.0.0.0`), and all six YouTube/Telegram values in the Portainer stack
  environment variables (or local `.env` for Compose substitution only, mode
  `0600`). Do not add an `env_file:` entry or mount `.env`.
- [ ] Deploy/recreate the stack. The image builds locally (`docker images
  yt-uploader` exists), the container starts using it, and becomes healthy. After
  a new commit is pushed (or the stack is manually redeployed), confirm a
  rebuild/recreate happens.

Verify metadata and filesystem:

- [ ] `docker inspect` shows user `10001:10001`, read-only root filesystem,
  `CapDrop` including `ALL` (or effective/bounding capabilities all zero inside
  the container), `NoNewPrivs`, not privileged, tmpfs `/tmp` with
  `noexec,nosuid,nodev`, memory/CPU/PID limits, and the bind mount
  `/mnt/data/yt-uploader:/data`.
- [ ] `/proc/1/status` inside the container shows `Uid: 10001 10001 10001 10001`,
  `Gid` 10001, `NoNewPrivs: 1`, and `CapInh/CapPrm/CapEff/CapBnd` all zero.
- [ ] `/app`, `/etc` are not writable; `/tmp` is writable but executing a file
  there fails (`Permission denied`); `/data` is writable and contains
  `yt-uploader.sqlite3`, `videos/`, and `tmp/`.
- [ ] The container has no mounted `.env`; `docker inspect` environment shows
  secrets only as environment values, and startup does not attempt to read a
  `.env` file.
- [ ] `docker logs` contain no secret values, tokens, or credentials.
- [ ] `ss -ltn` / `docker port` shows `8765` published only on the Tailscale IP
  (`<BIND_ADDR>:8765`), not `0.0.0.0` or `::`. The port is not reachable on the
  server's LAN/public IP.

API/network checks from the laptop:

- [ ] `curl -i http://<tailscale-ip>:8765/auth/check` without a token returns
  `401`; `/healthz`, `/docs`, `/openapi.json`, and `/uploads` also reject
  unauthenticated requests (docs/openapi are disabled).
- [ ] With the correct Bearer secret, `/auth/check` returns `204` and `/healthz`
  returns `200 {"ok":true}`.
- [ ] With a wrong Bearer secret, repeated requests eventually return `429`
  with `Retry-After`; after `AUTH_BLOCK_SECONDS` the correct secret works again.
- [ ] Waiting/restarting the container (no database deletion) keeps jobs/state;
  the healthcheck remains green.

## 4. Laptop installation and CLI configuration

On the laptop:

- [ ] Install `pipx`, then `pipx install ./cli` (or `pipx install --python
  /path/to/python3.15 ./cli`). Confirm `yt-up --help` works.
- [ ] If Python 3.15 is available, confirm the installed `yt-up` runs with it
  (`head -1 "$(command -v yt-up)"`, `yt-up --help`) and can upload a test file
  in fake mode or against the test server. If 3.15 is unavailable, mark this
  check not run.
- [ ] `yt-up config` with an invalid URL (ftp, whitespace, credentials, path,
  query) re-prompts or errors; a valid `http://<tailscale-ip>:8765` saves.
- [ ] The config file is `$XDG_CONFIG_HOME/yt-uploader/config.json` (or
  `~/.config/...`), mode `0600`, directory mode `0700`, and contains only
  `server_url`. No secret is stored.
- [ ] `YT_UPLOAD_URL` overrides the saved URL for a single invocation.
- [ ] Set a wrong `YT_UPLOAD_SECRET` (or enter a wrong secret at the hidden
  prompt) and try to upload a test file: authentication fails before any job or
  file data is created/sent (check `yt-up status`/server data directory). No
  secret appears in `ps` arguments, logs, or output.
- [ ] Confirm `yt-up` does not accept a secret option, and that `yt-up status`
  asks for a hidden secret (or uses the environment variable) without saving
  it.

## 5. Fake-mode end-to-end (before live uploads)

Use a fresh/disposable server stack with `FAKE_SERVICES=true` and only
`UPLOAD_SECRET` set, or the automated container test environment. Startup logs
must warn that fake services are active and that no real uploads/messages will
be sent.

- [ ] `yt-up /path/to/test.mp4` prompts for name (reject blank, `>100` chars,
  `<`/`>`), optional description, privacy with no default (reject blank/invalid,
  accept `private`/`unlisted`), and hidden secret.
- [ ] During/after transfer the terminal exits 0 and prints `Safe to close your
  laptop.` only after the server verifies the full file. `yt-up status` shows
  `done` with a fake `https://youtu.be/...` URL.
- [ ] `GET /fake/state` shows the fake video with the chosen title, description,
  and privacy, and fake Telegram messages in order: received → file verified and
  queued → upload started → YouTube upload finished/verifying processing →
  `Uploaded to YouTube as <privacy>: <title>` with URL. Real Telegram receives
  nothing.
- [ ] The server copy under `/mnt/data/yt-uploader/videos/` is gone after done;
  the laptop source video still exists.
- [ ] Duplicate: rerunning the same file with the same metadata reuses the
  existing job without a second fake video; changing only title, description, or
  privacy returns a conflict (exit 1) and no second fake video.
- [ ] Resume: interrupt the laptop during transfer (Ctrl-C or kill the client)
  after some chunks, rerun the same file/metadata, and verify it resumes from
  the committed offset and produces exactly one fake video. Close the laptop
  after `Safe to close...` and confirm the server still finishes.
- [ ] Wrong hash: create a job via API with a deliberately wrong `sha256` and
  PATCH its bytes at offset 0; verify the server deletes the bytes, resets offset
  to 0, reports the hash mismatch, sends an error notification, and creates no
  fake video. Cancel/clean up the job.
- [ ] `yt-up status`, `yt-up cancel <id>`, and `yt-up retry <id>` work as
  documented; cancelling removes the local server copy and suppresses pending
  notifications; cancelling a `done` job is rejected.
- [ ] Fake controls:
  - [ ] `drop_upload_chunks`: transfer retries and completes without a duplicate
    fake video.
  - [ ] `quota_failures`: job stays `queued`, sends a quota notice, and
    continues after advancing the fake clock past the quota reset.
  - [ ] `revoked`: first message names action-required YouTube authorization
    failure, automatic uploads stop, file is retained; clearing the control and
    using retry (or restarting) resumes.
  - [ ] `reject_videos`: first message names the rejection, file is retained;
    explicit retry after clearing resumes; otherwise no automatic retries.
  - [ ] `process_polls`: job stays `verifying`, polls `videos.list` with
    backoff, and does not send done/delete until `processed`; use
    `/fake/advance` to move time.
  - [ ] `telegram_failures`: when the `done` notification fails, the job stays
    `verifying` and the local file remains until a later delivery succeeds;
    then status becomes `done` and the file is deleted.
  - [ ] `session_expired`: action-required message; retry starts a fresh session
    with no duplicate video.
  - [ ] `POST /fake/reset` clears fake service state only; confirm jobs remain
    and understand it is not a substitute for production cleanup.
- [ ] Fake issue alert timing: with a permanent/action-required failure, set
  `FAILURE_WARNING_SECONDS` small and `RETRY_INTERVAL_SECONDS` small in a
  disposable stack (must satisfy `RETRY_INTERVAL_SECONDS >=
  RETRY_BASE_SECONDS`), or use fake clock advances. Verify the first failure
  message immediately names the needed action, no repeat issue alert occurs
  before the threshold, then “There's an issue ... Action is still needed.”
  repeats each interval thereafter (defaults: 7 days then daily) until resolved
  or cancelled.
- [ ] Disk/size checks on a disposable stack:
  - [ ] Set `MIN_FREE_GB` larger than available free space (or fill a test
    filesystem); creating an upload returns `507`/a clear "Not enough free disk
    space" error before creating a job or accepting chunks. Restore the value.
  - [ ] Set `MAX_SIZE_GB` below the test file size; both CLI/API reject it with a
    clear error and no job/YouTube upload. Restore the value.
- [ ] Authentication throttling check: wrong secret from the laptop IP produces
  401 and then 429 after `AUTH_MAX_FAILURES`; after `AUTH_BLOCK_SECONDS` the
  correct secret works. Confirm other routes (`/healthz`, `/fake/state`) are
  also protected.

## 6. Live YouTube uploads and failure handling

Only after fake-mode checks pass, set `FAKE_SERVICES=false` with the real six
YouTube/Telegram values on the production/test stack and recreate the container.
Start with a small test video, then a video larger than 8 MiB to exercise
multiple chunks. Example generator:

```sh
ffmpeg -y -f lavfi -i testsrc2=size=640x360:rate=30 -f lavfi -i \
  sine=frequency=440 -t 15 -c:v libx264 -preset ultrafast -b:v 6M \
  -minrate 6M -maxrate 6M -bufsize 12M -c:a aac -shortest \
  /tmp/yt-uploader-manual.mp4
ls -lh /tmp/yt-uploader-manual.mp4   # should exceed 8 MiB
```

### 6a. Private upload via CLI

- [ ] Run `yt-up /tmp/yt-uploader-manual.mp4` with no metadata flags.
- [ ] Prompts behave as specified: blank title re-prompts; title with `<`/`>`
  or >100 chars re-prompts; description optional; privacy has no default and
  rejects anything except `private`/`unlisted`; secret is hidden.
- [ ] Progress reports hashing, uploading (multiple chunks for a >8 MiB file),
  and server verification. `Safe to close your laptop.` appears only once the
  server verifies the full file.
- [ ] If YouTube processing takes a while, closing the laptop/stopping the CLI
  does not stop the server. `yt-up status` later shows progress/`verifying`.
- [ ] Telegram receives the sequence of messages ending with
  `Uploaded to YouTube as private: <title>` and a `youtu.be` URL. The final
  message arrives only after YouTube reports the video `processed`.
- [ ] Check YouTube Studio: exactly one new video, correct title/description,
  privacy **Private** (not public), channel correct, video plays/processes.
- [ ] The local server copy in `/mnt/data/yt-uploader/videos/` is deleted only
  after done; the laptop file still exists. `yt-up status` shows `done` and the
  URL. Container logs do not contain the secret/tokens.
- [ ] Repeat with an explicit `--privacy private`/`--title`/`--description` to
  confirm flags work and no prompts are shown for supplied fields.

### 6b. Unlisted upload via CLI

- [ ] Upload a different test video (or same file after cancelling/with a new
  video hash) and choose `unlisted`.
- [ ] Verify YouTube Studio shows **Unlisted**, the final Telegram message and
  `yt-up status` say unlisted, and the link is watchable by someone with the
  link but not listed publicly.

### 6c. Resume after interruption and duplicate safety

- [ ] Start an upload of a video large enough to take several seconds, then
  interrupt the client (Ctrl-C or close the laptop/network) mid-transfer.
- [ ] Check `yt-up status`: partial job remains `receiving` with a non-final
  offset and no YouTube video was created.
- [ ] Rerun the same command/file and choose the same metadata; it resumes from
  the server's offset and completes once. Confirm exactly one YouTube video.
- [ ] Rerun again with the same metadata after completion: it attaches/reports
  the existing job and creates no duplicate YouTube video.
- [ ] Rerun with different title/description/privacy: exit 1 conflict showing
  the existing job; no second YouTube upload.

### 6d. Authorization failure (revoked credentials) and recovery

Use a disposable/test stack and a test channel for this destructive credential
test.

- [ ] While the stack is running or before an upload, invalidate the refresh
  token: revoke the app's access in Google Account permissions, or temporarily
  replace `YOUTUBE_REFRESH_TOKEN` with an invalid value in the stack
  environment and recreate the container. Keep a way to restore/obtain a new
  token.
- [ ] Start an upload. Expected: after the server verifies the file, the job
  enters `retry_wait` with `action_required: true`; the first Telegram message
  immediately names YouTube authorization as the action needed; no automatic
  upload retries continue; the server file remains in
  `/mnt/data/yt-uploader/videos/`. If the CLI reaches this state after the
  `Safe...` line, it exits `2` and tells you to run `yt-up retry <id>`.
- [ ] Run `scripts/auth.py` again (or restore valid credentials), update
  `YOUTUBE_REFRESH_TOKEN` (and any changed OAuth values) in the Portainer stack
  environment, and recreate the container. On startup the auth-paused job is
  automatically made eligible and resumes. Alternatively, with valid
  credentials already configured, `yt-up retry <id>` resumes it without a
  restart.
- [ ] Confirm the upload completes to `done`, Telegram sends the final URL
  message, and the server file is deleted. If credentials are still invalid,
  no upload is attempted and the job stays action-required.

### 6e. Quota and disk behavior

- [ ] Real quota exhaustion is not forced on a production channel; use fake
  mode (section 5) to verify quota queueing and reset behavior. If quota
  exhaustion happens naturally, confirm the job stays `queued` (not failed),
  a quota Telegram notice is sent, and it continues after reset.
- [ ] On a disposable stack, verify `MIN_FREE_GB` and `MAX_SIZE_GB` rejection
  as in section 5 (the same server code paths apply in real mode).

### 6f. Cancel, retry, and permanent-video failure

- [ ] Fake mode: with a slow/failed job, run `yt-up cancel <id>`; confirm status
  `cancelled`, server copy deleted, pending notifications suppressed, and no
  YouTube deletion performed. Cancelling a done job is rejected.
- [ ] Fake mode with `reject_videos` set: verify rejection is action-required,
  file retained, no automatic retries, explicit retry after clearing and
  cancelling works. Live YouTube rejection is optional/skip if it would require
  uploading invalid content; if encountered, confirm the same message and
  retained-file behavior.

### 6g. Seven-day issue alerts

- [ ] With defaults, confirm the production env has
  `FAILURE_WARNING_SECONDS=604800` and `RETRY_INTERVAL_SECONDS=86400` (seven
  days, repeat daily). Do not wait a week for this test; use the accelerated or
  fake-clock check in section 5 on a disposable stack (`FAILURE_WARNING_SECONDS`
  and `RETRY_INTERVAL_SECONDS` temporarily reduced) to observe: immediate
  action-required message, silence before threshold, then issue alerts repeating
  each configured interval with the action still named. Restore defaults
  afterward.

### 6h. Telegram delivery failure keeps the file

- [ ] On a disposable stack use fake mode with `telegram_failures=1` and a
  completed YouTube job (or follow section 5): the `done` message fails, status
  remains `verifying`, the server file remains, and no done state is recorded.
  Advance time/retry delivery; when Telegram accepts the message, status becomes
  `done` and the file is removed.
- [ ] Optional live check on a disposable stack: temporarily use a wrong
  `TELEGRAM_BOT_TOKEN` (or block Telegram network) until the done notification
  fails, confirm the file is retained and no done message is lost; restore the
  token and confirm delivery followed by file deletion. Do not leave a
  production stack with a broken token.

## 7. Rofi/Sway desktop front end and desktop launcher

Prerequisites on the laptop: `yt-up config` completed; `ffmpeg`/`ffprobe`,
`rofi`, `wl-clipboard`, and `notify-send` available; running under Sway/Wayland.

- [ ] Run `upload-vid --install-desktop` (or `scripts/install-desktop.sh`).
  Confirm `~/.local/share/applications/upload-vid.desktop` contains
  `Terminal=false` and an absolute `Exec=` path to the pipx-installed
  `upload-vid`.
- [ ] Launch **Upload Video** from the Sway launcher/drun menu. The launcher
  starts without a terminal window.
- [ ] Copy a real video **path** to the clipboard (`wl-copy <path>` or select a
  path in a terminal/file manager) and launch `upload-vid`: it validates the
  path with `ffprobe`, then opens rofi prompts for name, description, privacy
  (no default), and the hidden upload secret.
- [ ] Copy a video file from a file manager (`text/uri-list`, including
  `file://` URI/percent-encoded spaces): it decodes the path, validates with
  `ffprobe`, and proceeds.
- [ ] Copy a non-existent path, an empty clipboard, a non-video file, or a URI
  on another host: validation fails with a visible notification and no upload
  request is sent. Confirm `ffprobe` rejection includes missing video stream.
- [ ] Press Esc at each prompt (name, description, privacy, secret): the
  front end exits silently (130), creates no job/file data, and sends no
  Telegram message. Try invalid name/privacy input: rofi re-prompts with an
  error message.
- [ ] Enter a wrong secret: failure is shown before file data is sent; no job is
  created; the secret appears nowhere in logs, notifications, config, or
  process arguments.
- [ ] Successful private upload via the launcher: the progress notification
  updates in place (single notification, not a stack), and the final
  notification reports uploaded/queued (private). Check YouTube Studio and the
  server copy as in section 6a. Repeat with `unlisted`.
- [ ] Duplicate with different metadata: the front end reports the conflict and
  does not start a second upload. Same metadata resumes/reuses the existing
  job.
- [ ] If the job reaches action-required after verification, rofi shows a
  critical “Upload needs attention” notification naming the problem (test with
  fake mode `revoked` or a revoked test-token stack); the exit code is 2 and
  `yt-up status`/`retry` can resolve it.
- [ ] Inspect running processes and notification bodies during a test: the
  secret is never present in argv/process listings, files under
  `~/.config`/`~/.local`, or notification text.

## 8. Production-like least-privilege confirmation

On the server, with the deployed stack (or using `scripts/verify-container.sh`
where Podman is available):

- [ ] Image runs as `10001:10001`; PID 1 is `python -m
  yt_uploader_server.main`; container is not privileged, has read-only root,
  drops all capabilities, sets no-new-privileges, uses non-host networking,
  limits CPUs/memory/PIDs, and only mounts `/mnt/data/yt-uploader` plus a tmpfs
  `/tmp`.
- [ ] The production image does not contain tests, CLI, scripts, `.env`,
  `Dockerfile`, or Compose files.
- [ ] Healthcheck (`python /app/healthcheck.py`) passes only when the worker is
  alive and authenticated; unauthenticated `/healthz` returns 401.
- [ ] Recreate/restart the container with a pending job and confirm the queue
  and YouTube resumable session/offset survive (no duplicate upload; fake mode
  can test this without consuming quota).

## 9. Cleanup and sign-off

- [ ] Cancel any leftover test jobs with `yt-up cancel <id>`; verify their
  server files are removed.
- [ ] Delete test videos from YouTube Studio manually if desired (the app never
  deletes them). Revoke test OAuth grants if reusing credentials or rotate any
  credential exposed during testing.
- [ ] Remove any temporary fake/dry-run stack and disposable data directory;
  restore production defaults (`FAKE_SERVICES=false`, `MIN_FREE_GB`,
  `MAX_SIZE_GB`, failure thresholds) in Portainer/Compose.
- [ ] `unset` any test secret/token shell variables and clear shell history if
  secrets were accidentally typed into commands.
- [ ] Record any deviations, especially Python-3.15 availability, OAuth Testing
  mode token expiry, or YouTube quota behavior, in `PROGRESS.md` or your notes.
