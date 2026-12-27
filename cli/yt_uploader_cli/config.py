from __future__ import annotations

import json
import os
import tempfile
import urllib.parse
from pathlib import Path

CONFIG_FILENAME = "config.json"
ENV_URL = "YT_UPLOAD_URL"
ENV_SECRET = "YT_UPLOAD_SECRET"


class ConfigProblem(Exception):
    """A user-facing configuration problem."""


def config_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME")
    if base:
        return Path(base).expanduser() / "yt-uploader"
    return Path.home() / ".config" / "yt-uploader"


def config_path() -> Path:
    return config_dir() / CONFIG_FILENAME


def normalize_server_url(value: str) -> str:
    raw = value.strip(" ")
    if not raw:
        raise ConfigProblem("Server URL is required")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ConfigProblem("Server URL must not contain whitespace or control characters")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme not in {"http", "https"}:
        raise ConfigProblem("Server URL must start with http:// or https://")
    if not parsed.hostname:
        raise ConfigProblem("Server URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigProblem("Server URL must not contain a username or password")
    if parsed.query or parsed.fragment:
        raise ConfigProblem("Server URL must not contain a query string or fragment")
    if parsed.path not in {"", "/"}:
        raise ConfigProblem("Server URL must not contain a path")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigProblem("Server URL has an invalid port") from exc
    host = parsed.hostname
    if ":" in host:
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port is not None else host
    return f"{parsed.scheme}://{netloc}"


def load_server_url() -> str | None:
    env_value = os.environ.get(ENV_URL)
    if env_value:
        return normalize_server_url(env_value)
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise ConfigProblem(f"Could not read {path}: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"server_url"}:
        raise ConfigProblem(f"{path} is not a valid yt-uploader config file")
    value = data.get("server_url")
    if not isinstance(value, str):
        raise ConfigProblem(f"{path} is not a valid yt-uploader config file")
    return normalize_server_url(value)


def save_server_url(value: str) -> str:
    """Store only the server URL. The secret is deliberately not accepted here."""
    url = normalize_server_url(value)
    directory = config_dir()
    directory.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    fd, temp_name = tempfile.mkstemp(prefix=".config-", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump({"server_url": url}, handle)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, config_path())
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
    return url


def display_config_path() -> str:
    return str(config_path())
