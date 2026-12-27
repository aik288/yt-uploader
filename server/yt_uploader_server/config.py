from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

CHUNK_SIZE = 8 * 1024 * 1024
FAKE_START_EPOCH = 1_700_000_000.0


class ConfigError(ValueError):
    """Configuration is missing or invalid."""


def _env(environ: dict[str, str], name: str) -> str | None:
    value = environ.get(name)
    if value is None or value == "":
        return None
    return value


def _required(environ: dict[str, str], name: str) -> str:
    value = _env(environ, name)
    if value is None or not value.strip():
        raise ConfigError(f"{name} is required")
    return value


def _number(
    environ: dict[str, str],
    name: str,
    default: float,
    *,
    minimum: float | None = None,
    integer: bool = False,
) -> float | int:
    raw = _env(environ, name)
    if raw is None:
        value: float | int = default
    else:
        try:
            value = int(raw) if integer else float(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} must be a number") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be at least {minimum:g}")
    return value


def _bool(environ: dict[str, str], name: str, default: bool = False) -> bool:
    raw = _env(environ, name)
    if raw is None:
        return default
    normal = raw.strip().lower()
    if normal in {"1", "true", "yes", "on"}:
        return True
    if normal in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be true or false")


@dataclass(frozen=True)
class Config:
    data_dir: Path
    upload_secret: str
    youtube_client_id: str
    youtube_client_secret: str
    youtube_refresh_token: str
    telegram_bot_token: str
    telegram_chat_id: str
    max_size_bytes: int
    min_free_bytes: int
    retry_base_seconds: float
    retry_interval_seconds: float
    failure_warning_seconds: float
    processing_poll_seconds: float
    processing_max_poll_seconds: float
    auth_max_failures: int
    auth_window_seconds: float
    auth_block_seconds: float
    fake_services: bool
    fake_start_epoch: float = FAKE_START_EPOCH
    listen_host: str = "0.0.0.0"
    listen_port: int = 8765

    @property
    def db_path(self) -> Path:
        return self.data_dir / "yt-uploader.sqlite3"

    @property
    def videos_dir(self) -> Path:
        return self.data_dir / "videos"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "Config":
        env = dict(os.environ if environ is None else environ)
        secret = _required(env, "UPLOAD_SECRET")
        if len(secret) < 16:
            raise ConfigError("UPLOAD_SECRET must be at least 16 characters")
        if "\n" in secret or "\r" in secret:
            raise ConfigError("UPLOAD_SECRET must not contain newlines")

        fake = _bool(env, "FAKE_SERVICES", False)

        def external(name: str) -> str:
            if fake:
                return env.get(name, "")
            return _required(env, name)

        max_size_gb = float(_number(env, "MAX_SIZE_GB", 50, minimum=0.000001))
        min_free_gb = float(_number(env, "MIN_FREE_GB", 5, minimum=0))
        retry_base = float(_number(env, "RETRY_BASE_SECONDS", 30, minimum=1))
        retry_interval = float(
            _number(env, "RETRY_INTERVAL_SECONDS", 86400, minimum=retry_base)
        )
        warning = float(
            _number(env, "FAILURE_WARNING_SECONDS", 604800, minimum=0)
        )
        poll = float(_number(env, "PROCESSING_POLL_SECONDS", 30, minimum=0.01))
        max_poll = float(
            _number(env, "PROCESSING_MAX_POLL_SECONDS", 600, minimum=poll)
        )

        data_dir = Path(env.get("DATA_DIR", "/data")).expanduser()
        if not data_dir.is_absolute():
            raise ConfigError("DATA_DIR must be an absolute path")
        listen_port = int(_number(env, "PORT", 8765, minimum=1, integer=True))
        if listen_port > 65535:
            raise ConfigError("PORT must be at most 65535")

        return cls(
            data_dir=data_dir,
            upload_secret=secret,
            youtube_client_id=external("YOUTUBE_CLIENT_ID"),
            youtube_client_secret=external("YOUTUBE_CLIENT_SECRET"),
            youtube_refresh_token=external("YOUTUBE_REFRESH_TOKEN"),
            telegram_bot_token=external("TELEGRAM_BOT_TOKEN"),
            telegram_chat_id=external("TELEGRAM_CHAT_ID"),
            max_size_bytes=max(1, int(max_size_gb * 1024**3)),
            min_free_bytes=max(0, int(min_free_gb * 1024**3)),
            retry_base_seconds=retry_base,
            retry_interval_seconds=retry_interval,
            failure_warning_seconds=warning,
            processing_poll_seconds=poll,
            processing_max_poll_seconds=max_poll,
            auth_max_failures=int(
                _number(env, "AUTH_MAX_FAILURES", 5, minimum=1, integer=True)
            ),
            auth_window_seconds=float(
                _number(env, "AUTH_WINDOW_SECONDS", 900, minimum=1)
            ),
            auth_block_seconds=float(
                _number(env, "AUTH_BLOCK_SECONDS", 900, minimum=1)
            ),
            fake_services=fake,
            fake_start_epoch=float(
                _number(env, "FAKE_START_EPOCH", FAKE_START_EPOCH, minimum=0)
            ),
            listen_host=env.get("LISTEN_HOST", "0.0.0.0"),
            listen_port=listen_port,
        )
