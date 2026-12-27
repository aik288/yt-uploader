#!/usr/bin/env bash
# Build the yt-uploader images and verify the production container's
# least-privilege settings and runtime behaviour.
#
# Container operations go through `distrobox-host-exec podman` by default.
# Set PODMAN_CMD=podman to use Podman directly (for example on the server).
# Only images/containers named yt-uploader* are created, inspected or removed.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
read -r -a PODMAN <<< "${PODMAN_CMD:-distrobox-host-exec podman}"
OUT_DIR="$REPO_ROOT/test-output"
mkdir -p "$OUT_DIR"

SMOKE_NAME="yt-uploader-smoke"
TEST_NAME="yt-uploader-test"
SMOKE_DATA=""

cleanup() {
  "${PODMAN[@]}" rm -f "$SMOKE_NAME" "$TEST_NAME" >/dev/null 2>&1 || true
  if [[ -n "$SMOKE_DATA" && -d "$SMOKE_DATA" ]]; then
    if ! rm -rf "$SMOKE_DATA" >/dev/null 2>&1; then
      # Rootless Podman maps the container UID to a subuid, so the container's
      # 0700 state directories may need namespace-root removal.
      "${PODMAN[@]}" unshare rm -rf "$SMOKE_DATA" >/dev/null 2>&1 || true
    fi
  fi
}
trap cleanup EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

assert_eq() {
  local label="$1" expected="$2" actual="$3"
  if [[ "$actual" != "$expected" ]]; then
    fail "$label: expected [$expected], got [$actual]"
  fi
  echo "ok: $label = $actual"
}

assert_contains() {
  local label="$1" needle="$2" haystack="$3"
  if [[ "$haystack" != *"$needle"* ]]; then
    fail "$label: expected to find [$needle] in [$haystack]"
  fi
  echo "ok: $label contains $needle"
}

# Remove only containers owned by this project, in case a prior run was killed.
"${PODMAN[@]}" rm -f "$SMOKE_NAME" "$TEST_NAME" >/dev/null 2>&1 || true

echo "==> Building test image yt-uploader:test"
if ! "${PODMAN[@]}" build --format docker --target test -t yt-uploader:test "$REPO_ROOT" \
    > "$OUT_DIR/build-test.log" 2>&1; then
  tail -60 "$OUT_DIR/build-test.log" >&2
  fail "test image build failed"
fi

echo "==> Building production image yt-uploader"
if ! "${PODMAN[@]}" build --format docker -t yt-uploader "$REPO_ROOT" \
    > "$OUT_DIR/build-prod.log" 2>&1; then
  tail -60 "$OUT_DIR/build-prod.log" >&2
  fail "production image build failed"
fi

echo "==> Running full unit/integration/E2E suite in a hardened container"
if ! "${PODMAN[@]}" run --rm --name "$TEST_NAME" \
    --read-only \
    --network none \
    --tmpfs /tmp:rw,nosuid,nodev,size=256m \
    --cap-drop ALL \
    --security-opt no-new-privileges \
    --pids-limit 256 \
    --memory 512m \
    --cpus 1 \
    --env YT_UPLOADER_EXPECT_HARDENED=1 \
    yt-uploader:test > "$OUT_DIR/container-test-hardened.log" 2>&1; then
  tail -80 "$OUT_DIR/container-test-hardened.log" >&2
  fail "hardened container test suite failed"
fi
tail -5 "$OUT_DIR/container-test-hardened.log"

echo "==> Checking production image metadata"
IMAGE_USER="$("${PODMAN[@]}" image inspect yt-uploader --format '{{.Config.User}}')"
assert_eq "production image user" "10001:10001" "$IMAGE_USER"
ENTRYPOINT="$("${PODMAN[@]}" image inspect yt-uploader --format '{{json .Config.Entrypoint}}')"
assert_eq "production image entrypoint" '["python","-m","yt_uploader_server.main"]' "$ENTRYPOINT"
WORKDIR="$("${PODMAN[@]}" image inspect yt-uploader --format '{{.Config.WorkingDir}}')"
assert_eq "production image workdir" "/app" "$WORKDIR"
EXPOSED="$("${PODMAN[@]}" image inspect yt-uploader --format '{{json .Config.ExposedPorts}}')"
assert_contains "production image exposed port" "8765/tcp" "$EXPOSED"
HEALTHCHECK="$("${PODMAN[@]}" image inspect yt-uploader --format '{{json .Config.Healthcheck}}')"
assert_contains "production image healthcheck" "/app/healthcheck.py" "$HEALTHCHECK"
IMAGE_ENV="$("${PODMAN[@]}" image inspect yt-uploader --format '{{json .Config.Env}}')"
for secret_name in UPLOAD_SECRET YOUTUBE_CLIENT_ID YOUTUBE_CLIENT_SECRET YOUTUBE_REFRESH_TOKEN TELEGRAM_BOT_TOKEN TELEGRAM_CHAT_ID; do
  if [[ "$IMAGE_ENV" == *"$secret_name="* ]]; then
    fail "production image must not embed $secret_name"
  fi
done
echo "ok: production image embeds no credentials"

SMOKE_DATA="$(mktemp -d "$OUT_DIR/container-smoke.XXXXXX")"
chmod 0777 "$SMOKE_DATA"
SMOKE_SECRET="smoke-$(head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n')"

echo "==> Starting production container yt-uploader-smoke"
"${PODMAN[@]}" run -d --name "$SMOKE_NAME" \
  --read-only \
  --tmpfs /tmp:rw,noexec,nosuid,nodev,size=64m \
  --cap-drop ALL \
  --security-opt no-new-privileges \
  --pids-limit 256 \
  --memory 512m \
  --cpus 1 \
  --user 10001:10001 \
  --volume "$SMOKE_DATA:/data:Z" \
  --env "UPLOAD_SECRET=$SMOKE_SECRET" \
  --env FAKE_SERVICES=true \
  --env DATA_DIR=/data \
  yt-uploader >/dev/null

HEALTHY=0
for _ in $(seq 1 80); do
  if ! "${PODMAN[@]}" exec "$SMOKE_NAME" python /app/healthcheck.py >/dev/null 2>&1; then
    RUNNING="$("${PODMAN[@]}" inspect --format '{{.State.Running}}' "$SMOKE_NAME" 2>/dev/null || echo false)"
    if [[ "$RUNNING" != "true" ]]; then
      "${PODMAN[@]}" logs "$SMOKE_NAME" >&2 || true
      fail "production container exited before becoming healthy"
    fi
    sleep 0.25
    continue
  fi
  HEALTHY=1
  break
done
[[ "$HEALTHY" == "1" ]] || fail "production container did not become healthy"
echo "ok: authenticated healthcheck succeeds"

echo "==> Checking production container configuration and filesystem"
assert_eq "container user" "10001:10001" \
  "$("${PODMAN[@]}" inspect --format '{{.Config.User}}' "$SMOKE_NAME")"
assert_eq "container pid1 uid" "10001" \
  "$("${PODMAN[@]}" exec "$SMOKE_NAME" id -u)"
assert_eq "container pid1 gid" "10001" \
  "$("${PODMAN[@]}" exec "$SMOKE_NAME" id -g)"
assert_eq "container read-only rootfs" "true" \
  "$("${PODMAN[@]}" inspect --format '{{.HostConfig.ReadonlyRootfs}}' "$SMOKE_NAME")"
assert_eq "container privileged" "false" \
  "$("${PODMAN[@]}" inspect --format '{{.HostConfig.Privileged}}' "$SMOKE_NAME")"
CAP_DROP="$("${PODMAN[@]}" inspect --format '{{json .HostConfig.CapDrop}}' "$SMOKE_NAME")"
if [[ "$CAP_DROP" == "null" || "$CAP_DROP" == "[]" || -z "$CAP_DROP" ]]; then
  fail "container must explicitly drop capabilities"
fi
# Podman expands ALL into the capabilities available in the user namespace;
# the inside-container check verifies the effective and bounding sets are 0.
echo "ok: capability drops expanded by Podman"
CAP_ADD="$("${PODMAN[@]}" inspect --format '{{json .HostConfig.CapAdd}}' "$SMOKE_NAME")"
if [[ "$CAP_ADD" != "null" && "$CAP_ADD" != "[]" ]]; then
  fail "container must not add capabilities: $CAP_ADD"
fi
echo "ok: no added capabilities"
SECURITY_OPT="$("${PODMAN[@]}" inspect --format '{{json .HostConfig.SecurityOpt}}' "$SMOKE_NAME")"
assert_contains "container security options" "no-new-privileges" "$SECURITY_OPT"
assert_eq "container pid limit" "256" \
  "$("${PODMAN[@]}" inspect --format '{{.HostConfig.PidsLimit}}' "$SMOKE_NAME")"
assert_eq "container memory limit" "536870912" \
  "$("${PODMAN[@]}" inspect --format '{{.HostConfig.Memory}}' "$SMOKE_NAME")"
assert_eq "container cpu limit (nano)" "1000000000" \
  "$("${PODMAN[@]}" inspect --format '{{.HostConfig.NanoCpus}}' "$SMOKE_NAME")"
TMPFS="$("${PODMAN[@]}" inspect --format '{{json .HostConfig.Tmpfs}}' "$SMOKE_NAME")"
for option in noexec nosuid nodev; do
  assert_contains "tmpfs option" "$option" "$TMPFS"
done
NETWORK_MODE="$("${PODMAN[@]}" inspect --format '{{.HostConfig.NetworkMode}}' "$SMOKE_NAME")"
if [[ "$NETWORK_MODE" == "host" || "$NETWORK_MODE" == container:* ]]; then
  fail "container must not share the host network: $NETWORK_MODE"
fi
echo "ok: container network mode = $NETWORK_MODE"
BINDS="$("${PODMAN[@]}" inspect --format '{{json .HostConfig.Binds}}' "$SMOKE_NAME")"
assert_contains "data bind mount" "$SMOKE_DATA:/data" "$BINDS"

"${PODMAN[@]}" exec -i "$SMOKE_NAME" python - <<'PY'
import errno
import os
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

assert os.geteuid() == 10001
assert os.getegid() == 10001

status = {}
for line in Path("/proc/1/status").read_text().splitlines():
    key, sep, value = line.partition(":")
    if sep:
        status[key] = value.strip()
assert status["NoNewPrivs"] == "1"
for key in ("CapInh", "CapPrm", "CapEff", "CapBnd"):
    assert int(status[key], 16) == 0, (key, status[key])

mounts = {}
for line in Path("/proc/self/mountinfo").read_text().splitlines():
    before, sep, _ = line.partition(" - ")
    if sep:
        fields = before.split()
        mounts[fields[4]] = set(fields[5].split(","))
assert "ro" in mounts["/"], mounts["/"]
tmp_opts = mounts["/tmp"]
assert {"rw", "noexec", "nosuid", "nodev"} <= tmp_opts, tmp_opts

# The production image contains only the server and healthcheck.
assert Path("/app/yt_uploader_server").is_dir()
assert Path("/app/healthcheck.py").is_file()
for absent in ("/app/tests", "/app/cli", "/app/scripts", "/app/.env",
               "/app/Dockerfile", "/app/docker-compose.yml",
               "/app/server/requirements.txt"):
    assert not Path(absent).exists(), absent

# Only the data bind mount and /tmp are writable.
try:
    with open("/app/yt-uploader-probe", "w") as handle:
        handle.write("x")
    raise AssertionError("/app unexpectedly writable")
except OSError as exc:
    assert exc.errno in (errno.EACCES, errno.EROFS), exc

# /tmp is writable but noexec.
probe = Path("/tmp/yt-uploader-exec-probe")
probe.write_text("#!/bin/sh\nexit 0\n")
probe.chmod(0o755)
try:
    try:
        subprocess.run([str(probe)], check=False)
    except PermissionError:
        pass
    else:
        raise AssertionError("/tmp unexpectedly executable")
finally:
    probe.unlink()

# /data is the writable bind mount and the app created its state there.
for required in ("/data/yt-uploader.sqlite3", "/data/videos", "/data/tmp"):
    assert Path(required).exists(), required
data_probe = Path("/data/tmp/yt-uploader-probe")
data_probe.write_text("ok")
assert data_probe.read_text() == "ok"
data_probe.unlink()

# Unauthenticated requests are rejected, including the health endpoint.
try:
    urllib.request.urlopen("http://127.0.0.1:8765/healthz", timeout=5)
    raise AssertionError("/healthz accepted an unauthenticated request")
except urllib.error.HTTPError as exc:
    assert exc.code == 401, exc.code
PY
echo "ok: inside-container privilege and runtime checks pass"

CMDLINE="$("${PODMAN[@]}" exec "$SMOKE_NAME" python -c 'from pathlib import Path; print(Path("/proc/1/cmdline").read_bytes().replace(b"\0", b" ").decode())')"
assert_contains "pid1 command line" "yt_uploader_server.main" "$CMDLINE"
if [[ "$CMDLINE" == *"$SMOKE_SECRET"* ]]; then
  fail "secret leaked into command line"
fi

LOGS="$("${PODMAN[@]}" logs "$SMOKE_NAME" 2>&1)"
if [[ "$LOGS" == *"$SMOKE_SECRET"* ]]; then
  fail "secret leaked into container logs"
fi
assert_contains "startup log" "FAKE_SERVICES=true" "$LOGS"
echo "ok: secret not present in process command line or logs"

for required in yt-uploader.sqlite3 videos tmp; do
  [[ -e "$SMOKE_DATA/$required" ]] || fail "missing host data path $required"
done
echo "ok: state persisted under the host bind mount"

"${PODMAN[@]}" stop -t 15 "$SMOKE_NAME" >/dev/null
"${PODMAN[@]}" rm -f "$SMOKE_NAME" >/dev/null
echo "PASS: container image, tests and least-privilege checks succeeded"
