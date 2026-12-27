from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
COMPOSE = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
ACTIVE_COMPOSE = "\n".join(
    line for line in COMPOSE.splitlines() if not line.lstrip().startswith("#")
)
IGNORE = (ROOT / ".gitignore").read_text(encoding="utf-8")
DOCKERIGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")


def _compose_service_block() -> str:
    assert "\n  yt-uploader:\n" in ACTIVE_COMPOSE
    return ACTIVE_COMPOSE.split("\n  yt-uploader:\n", 1)[1]


def test_compose_builds_local_image_without_env_files():
    service = _compose_service_block()
    assert service.startswith("    image: yt-uploader\n")
    build = re.search(r"(?ms)^    build:\n(.*?)(?=^    \S)", service)
    assert build is not None
    assert "      context: .\n" in build.group(1)
    assert "      dockerfile: Dockerfile\n" in build.group(1)
    assert "args:" not in build.group(1)
    assert "\n    pull_policy: build\n" in service
    assert "env_file" not in ACTIVE_COMPOSE
    assert "docker.sock" not in ACTIVE_COMPOSE
    assert "network_mode: host" not in ACTIVE_COMPOSE
    assert "privileged: true" not in ACTIVE_COMPOSE
    assert not re.search(r"(?m)^secrets:", ACTIVE_COMPOSE)
    assert not re.search(r"(?m)^volumes:", ACTIVE_COMPOSE)


def test_compose_uses_only_bind_mount_and_no_named_volumes():
    service = _compose_service_block()
    volumes = re.search(r"(?ms)^    volumes:\n(.*?)(?=^    \S)", service)
    assert volumes is not None
    entries = [
        line.strip()[2:].strip()
        for line in volumes.group(1).splitlines()
        if line.strip().startswith("- ")
    ]
    assert entries == ["/mnt/data/yt-uploader:/data:Z"]
    assert ":rw" not in entries[0].split(":", 1)[1]
    assert "ro" not in entries[0].split(":", 2)[-1:]


def test_compose_hardening_and_resource_limits():
    service = _compose_service_block()
    assert '\n    user: "10001:10001"\n' in service
    assert "\n    read_only: true\n" in service
    assert "\n    privileged: false\n" in service
    assert "      - ALL\n" in service
    assert "      - no-new-privileges:true\n" in service
    assert "\n    restart: unless-stopped\n" in service
    assert "\n    mem_limit: 512m\n" in service
    assert "\n    cpus: 1.0\n" in service
    assert "\n    pids_limit: 256\n" in service
    tmpfs = re.search(r"(?ms)^    tmpfs:\n(.*?)(?=^    \S)", service)
    assert tmpfs is not None
    assert "/tmp:rw,noexec,nosuid,nodev,size=64m" in tmpfs.group(1)


def test_compose_port_is_bound_to_tailscale_address_variable():
    service = _compose_service_block()
    ports = re.search(r"(?ms)^    ports:\n(.*?)(?=^    \S)", service)
    assert ports is not None
    port_lines = [
        line.strip()[2:].strip()
        for line in ports.group(1).splitlines()
        if line.strip().startswith("- ")
    ]
    assert len(port_lines) == 1
    port = port_lines[0]
    assert port.startswith('"${BIND_ADDR:?')
    assert port.endswith('}:8765:8765"')
    assert "0.0.0.0" not in port
    assert "127.0.0.1" not in port
    # No default fallback is provided for BIND_ADDR.
    assert ":-" not in port


def test_compose_secrets_come_only_from_stack_environment_variables():
    service = _compose_service_block()
    environment = re.search(r"(?ms)^    environment:\n(.*?)(?=^    \S)", service)
    assert environment is not None
    env_lines = [
        line.strip()
        for line in environment.group(1).splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    mapping = {}
    for line in env_lines:
        key, _, value = line.partition(":")
        mapping[key.strip()] = value.strip().strip('"')
    required = [
        "UPLOAD_SECRET",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "YOUTUBE_REFRESH_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    ]
    for name in required:
        assert name in mapping
        assert mapping[name].startswith("${") and mapping[name].endswith("}")
        assert ":?Set" in mapping[name] or ":-}" in mapping[name]
    assert mapping["UPLOAD_SECRET"].startswith("${UPLOAD_SECRET:?")
    assert mapping["FAKE_SERVICES"] == "${FAKE_SERVICES:-false}"
    assert mapping["DATA_DIR"] == "/data"
    assert not re.search(r"(?i)(password|token|secret)\s*[:=]\s*[A-Za-z0-9]", COMPOSE)


def test_compose_has_healthcheck_and_only_expected_ports():
    service = _compose_service_block()
    health = re.search(r"(?ms)^    healthcheck:\n(.*?)(?=^    \S)", service)
    assert health is not None
    assert '["CMD", "python", "/app/healthcheck.py"]' in health.group(1)
    assert '\n    expose:\n      - "8765"\n' in service


def test_dockerfile_production_stage_is_non_root_python312_and_minimal():
    assert "python:3.12-slim-bookworm@sha256:" in DOCKERFILE
    assert "FROM deps AS production" in DOCKERFILE
    production = DOCKERFILE.split("FROM deps AS production", 1)[1]
    assert "USER 10001:10001" in production
    assert "COPY server/yt_uploader_server /app/yt_uploader_server" in production
    assert "COPY server/healthcheck.py /app/healthcheck.py" in production
    assert "COPY cli" not in production
    assert "COPY tests" not in production
    assert "USER root" not in production
    assert "ENTRYPOINT [\"python\", \"-m\", \"yt_uploader_server.main\"]" in production
    assert "HEALTHCHECK" in production
    # No secrets or local env files can enter through a Docker build copy.
    assert not re.search(r"(?m)^\s*(COPY|ADD)\s+.*\.env", DOCKERFILE)
    assert not re.search(r"(?m)^\s*ENV\s+.*(SECRET|TOKEN|CHAT_ID)", DOCKERFILE)
    assert "PIP_NO_CACHE_DIR=1" in DOCKERFILE
    assert "PYTHONDONTWRITEBYTECODE=1" in DOCKERFILE
    assert "groupadd --gid 10001" in DOCKERFILE
    assert "--uid 10001 --gid 10001" in DOCKERFILE


def test_requirements_are_fully_pinned_and_separate_runtime_from_test_tools():
    runtime_lines = [
        line.strip()
        for line in (ROOT / "server" / "requirements.txt").read_text().splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    test_lines = [
        line.strip()
        for line in (ROOT / "server" / "requirements-test.txt")
        .read_text()
        .splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    pin = re.compile(r"^[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+$")
    for line in runtime_lines + test_lines:
        assert pin.match(line), f"not an exact pin: {line}"
    runtime_names = {line.split("==")[0].lower() for line in runtime_lines}
    test_names = {line.split("==")[0].lower() for line in test_lines}
    assert not (runtime_names & test_names)
    assert {"fastapi", "uvicorn", "google-api-python-client", "google-auth", "httpx"} <= runtime_names
    assert {"pytest", "typer"} <= test_names
    assert "sqlite3" not in runtime_names
    # No duplicate pins within a file.
    for lines in (runtime_lines, test_lines):
        names = [line.split("==")[0].lower() for line in lines]
        assert len(names) == len(set(names))


def test_local_env_files_are_ignored_by_git_and_docker_build_context():
    ignore_lines = [line.strip() for line in IGNORE.splitlines()]
    dockerignore_lines = [line.strip() for line in DOCKERIGNORE.splitlines()]
    assert ".env" in ignore_lines
    assert ".env" in dockerignore_lines
    assert ".env.*" in dockerignore_lines
    assert ".git" in dockerignore_lines
    assert ".venv" in dockerignore_lines
    assert "**/__pycache__" in dockerignore_lines
    # The app source does not read dotenv files.
    for base in (ROOT / "server", ROOT / "cli" / "yt_uploader_cli"):
        for path in base.rglob("*.py"):
            if base.name == "tests":
                continue
            text = path.read_text(encoding="utf-8")
            assert "dotenv" not in text.lower()
            assert "load_dotenv" not in text
            assert "env_file" not in text
