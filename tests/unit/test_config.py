from __future__ import annotations

import pytest

from yt_uploader_server.config import Config, ConfigError

REAL_ENV = {
    "UPLOAD_SECRET": "s" * 16,
    "YOUTUBE_CLIENT_ID": "client-id",
    "YOUTUBE_CLIENT_SECRET": "client-secret",
    "YOUTUBE_REFRESH_TOKEN": "refresh-token",
    "TELEGRAM_BOT_TOKEN": "bot-token",
    "TELEGRAM_CHAT_ID": "12345",
    "DATA_DIR": "/mnt/test-data",
}


def test_real_mode_reads_all_credentials_and_defaults():
    config = Config.from_env(REAL_ENV)
    assert config.upload_secret == "s" * 16
    assert config.data_dir.as_posix() == "/mnt/test-data"
    assert config.max_size_bytes == 50 * 1024**3
    assert config.retry_base_seconds == 30
    assert config.retry_interval_seconds == 86400
    assert config.failure_warning_seconds == 7 * 86400
    assert config.fake_services is False


@pytest.mark.parametrize(
    "missing",
    [
        "UPLOAD_SECRET",
        "YOUTUBE_CLIENT_ID",
        "YOUTUBE_CLIENT_SECRET",
        "YOUTUBE_REFRESH_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_CHAT_ID",
    ],
)
def test_real_mode_refuses_missing_required_value(missing):
    env = dict(REAL_ENV)
    env.pop(missing)
    with pytest.raises(ConfigError, match=missing):
        Config.from_env(env)


def test_whitespace_required_value_is_rejected():
    env = dict(REAL_ENV, TELEGRAM_CHAT_ID="   ")
    with pytest.raises(ConfigError, match="TELEGRAM_CHAT_ID"):
        Config.from_env(env)


def test_short_upload_secret_is_rejected():
    env = dict(REAL_ENV, UPLOAD_SECRET="too-short")
    with pytest.raises(ConfigError, match="at least 16"):
        Config.from_env(env)


def test_upload_secret_with_newline_is_rejected():
    env = dict(REAL_ENV, UPLOAD_SECRET="x" * 16 + "\n")
    with pytest.raises(ConfigError, match="newlines"):
        Config.from_env(env)


def test_fake_mode_needs_only_upload_secret():
    config = Config.from_env(
        {"UPLOAD_SECRET": "x" * 16, "FAKE_SERVICES": "true", "DATA_DIR": "/tmp/x"}
    )
    assert config.fake_services is True
    assert config.youtube_client_id == ""
    assert config.telegram_bot_token == ""


@pytest.mark.parametrize("value", ["true", "TRUE", "1", "yes", "on"])
def test_fake_boolean_values(value):
    config = Config.from_env(
        {"UPLOAD_SECRET": "x" * 16, "FAKE_SERVICES": value, "DATA_DIR": "/tmp/x"}
    )
    assert config.fake_services is True


def test_invalid_fake_boolean_is_rejected():
    with pytest.raises(ConfigError, match="true or false"):
        Config.from_env(
            {"UPLOAD_SECRET": "x" * 16, "FAKE_SERVICES": "maybe", "DATA_DIR": "/tmp/x"}
        )


def test_retry_interval_cannot_be_shorter_than_base():
    env = {
        "UPLOAD_SECRET": "x" * 16,
        "FAKE_SERVICES": "true",
        "DATA_DIR": "/tmp/x",
        "RETRY_BASE_SECONDS": "100",
        "RETRY_INTERVAL_SECONDS": "50",
    }
    with pytest.raises(ConfigError, match="RETRY_INTERVAL_SECONDS"):
        Config.from_env(env)


def test_processing_max_cannot_be_shorter_than_poll():
    env = {
        "UPLOAD_SECRET": "x" * 16,
        "FAKE_SERVICES": "true",
        "DATA_DIR": "/tmp/x",
        "PROCESSING_POLL_SECONDS": "100",
        "PROCESSING_MAX_POLL_SECONDS": "50",
    }
    with pytest.raises(ConfigError, match="PROCESSING_MAX_POLL_SECONDS"):
        Config.from_env(env)


@pytest.mark.parametrize("value", ["abc", "0", "-1"])
def test_invalid_max_size(value):
    env = {
        "UPLOAD_SECRET": "x" * 16,
        "FAKE_SERVICES": "true",
        "DATA_DIR": "/tmp/x",
        "MAX_SIZE_GB": value,
    }
    with pytest.raises(ConfigError, match="MAX_SIZE_GB"):
        Config.from_env(env)


def test_relative_data_dir_is_rejected():
    env = {
        "UPLOAD_SECRET": "x" * 16,
        "FAKE_SERVICES": "true",
        "DATA_DIR": "relative/data",
    }
    with pytest.raises(ConfigError, match="absolute"):
        Config.from_env(env)


def test_config_ignores_dotenv_files_and_reads_only_the_process_environment(
    tmp_path, monkeypatch
):
    values = {
        "UPLOAD_SECRET": "secret-from-dotenv",
        "YOUTUBE_CLIENT_ID": "id",
        "YOUTUBE_CLIENT_SECRET": "secret",
        "YOUTUBE_REFRESH_TOKEN": "token",
        "TELEGRAM_BOT_TOKEN": "bot",
        "TELEGRAM_CHAT_ID": "1",
        "DATA_DIR": str(tmp_path / "data"),
    }
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items()),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UPLOAD_SECRET", raising=False)
    for key in values:
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ConfigError, match="UPLOAD_SECRET is required"):
        Config.from_env()
    # Even with the full set present, only the mapping passed in is used.
    config = Config.from_env(values)
    assert config.upload_secret == "secret-from-dotenv"
    for key in ("YOUTUBE_CLIENT_ID", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(ConfigError, match="UPLOAD_SECRET is required"):
        Config.from_env()


def test_fractional_gb_and_custom_retry_values():
    env = {
        "UPLOAD_SECRET": "x" * 16,
        "FAKE_SERVICES": "true",
        "DATA_DIR": "/tmp/x",
        "MAX_SIZE_GB": "0.5",
        "MIN_FREE_GB": "0.25",
        "RETRY_BASE_SECONDS": "2",
        "RETRY_INTERVAL_SECONDS": "100",
        "FAILURE_WARNING_SECONDS": "7",
        "AUTH_MAX_FAILURES": "3",
        "AUTH_WINDOW_SECONDS": "60",
        "AUTH_BLOCK_SECONDS": "120",
    }
    config = Config.from_env(env)
    assert config.max_size_bytes == 512 * 1024**2
    assert config.min_free_bytes == 256 * 1024**2
    assert config.retry_base_seconds == 2
    assert config.retry_interval_seconds == 100
    assert config.failure_warning_seconds == 7
    assert config.auth_max_failures == 3
    assert config.auth_window_seconds == 60
    assert config.auth_block_seconds == 120
