from __future__ import annotations

import json
import os
import stat

import pytest

from yt_uploader_cli.config import (
    ConfigProblem,
    config_path,
    load_server_url,
    normalize_server_url,
    save_server_url,
)


@pytest.fixture
def xdg(tmp_path, monkeypatch):
    base = tmp_path / "xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(base))
    monkeypatch.delenv("YT_UPLOAD_URL", raising=False)
    return base


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("http://100.64.0.5:8765", "http://100.64.0.5:8765"),
        ("https://yt.example.ts.net/", "https://yt.example.ts.net"),
        ("  http://127.0.0.1:8765/  ", "http://127.0.0.1:8765"),
        ("http://[fd7a:115c:a1e0::1]:8765", "http://[fd7a:115c:a1e0::1]:8765"),
    ],
)
def test_normalize_server_url(value, expected):
    assert normalize_server_url(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "ftp://example.com",
        "example.com:8765",
        "http://",
        "http://user:pass@example.com",
        "http://example.com/path",
        "http://example.com?x=1",
        "http://example.com#frag",
        "http://example.com:notaport",
        "http://example.com:99999",
        "http://exa mple.com",
        "http://example.com\n",
    ],
)
def test_invalid_server_urls_are_rejected(value):
    with pytest.raises(ConfigProblem):
        normalize_server_url(value)


def test_config_stores_only_url_with_private_permissions(xdg, monkeypatch):
    monkeypatch.delenv("YT_UPLOAD_SECRET", raising=False)
    saved = save_server_url("http://100.64.0.5:8765/")
    assert saved == "http://100.64.0.5:8765"
    path = config_path()
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    data = json.loads(path.read_text())
    assert data == {"server_url": "http://100.64.0.5:8765"}
    assert "secret" not in path.read_text().lower()
    assert load_server_url() == "http://100.64.0.5:8765"


def test_env_url_overrides_file(xdg, monkeypatch):
    save_server_url("http://127.0.0.1:1111")
    monkeypatch.setenv("YT_UPLOAD_URL", "http://127.0.0.1:2222")
    assert load_server_url() == "http://127.0.0.1:2222"


def test_missing_config_returns_none(xdg):
    assert load_server_url() is None


def test_corrupt_or_unexpected_config_keys_are_rejected(xdg):
    path = config_path()
    path.parent.mkdir(parents=True)
    path.write_text("not json")
    with pytest.raises(ConfigProblem):
        load_server_url()
    path.write_text(json.dumps({"server_url": "http://127.0.0.1:1", "secret": "oops"}))
    with pytest.raises(ConfigProblem):
        load_server_url()
