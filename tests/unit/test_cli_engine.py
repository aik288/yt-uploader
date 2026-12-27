from __future__ import annotations

from pathlib import Path

import pytest

from yt_uploader_cli import cli as cli_module
from yt_uploader_cli.config import load_server_url, save_server_url
from yt_uploader_cli.engine import (
    AuthError,
    DESCRIPTION_MAX,
    TITLE_MAX,
    UploadEngine,
    UploadRejected,
    hash_file,
    validate_description,
    validate_privacy,
    validate_title,
)


def test_title_rules():
    assert validate_title("Hello") == "Hello"
    assert validate_title("é" * TITLE_MAX) == "é" * TITLE_MAX
    for bad in ["", "   ", "x" * (TITLE_MAX + 1), "a < b", "a > b"]:
        with pytest.raises(ValueError):
            validate_title(bad)


def test_description_and_privacy_rules():
    assert validate_description("") == ""
    assert validate_description("d" * DESCRIPTION_MAX) == "d" * DESCRIPTION_MAX
    with pytest.raises(ValueError):
        validate_description("d" * (DESCRIPTION_MAX + 1))
    assert validate_privacy("private") == "private"
    assert validate_privacy("unlisted") == "unlisted"
    for bad in ["", "public", "Private", "UNLISTED", " private"]:
        with pytest.raises(ValueError):
            validate_privacy(bad)


def test_hash_file_reads_in_blocks_and_reports_progress(tmp_path):
    data = (b"0123456789abcdef" * 100_000) + b"tail"
    path = tmp_path / "clip.bin"
    path.write_bytes(data)
    events = []
    import hashlib

    digest, size = hash_file(path, lambda phase, done, total: events.append((phase, done, total)))
    assert digest == hashlib.sha256(data).hexdigest()
    assert size == len(data)
    assert events and events[-1] == ("hashing", len(data), len(data))
    assert all(phase == "hashing" for phase, _, _ in events)


def test_secret_comes_from_env_or_hidden_prompt_never_argv(monkeypatch):
    monkeypatch.setenv("YT_UPLOAD_SECRET", "env-secret")
    assert cli_module.get_upload_secret(prompt=lambda _: "should-not-be-used") == "env-secret"
    monkeypatch.delenv("YT_UPLOAD_SECRET")
    prompts = []

    def fake_prompt(label):
        prompts.append(label)
        return "typed-hidden-secret"

    assert cli_module.get_upload_secret(prompt=fake_prompt) == "typed-hidden-secret"
    assert len(prompts) == 1
    # getpass.getpass is the default callable, i.e. the secret is hidden.
    import inspect

    assert inspect.signature(cli_module.get_upload_secret).parameters["prompt"].default is __import__("getpass").getpass


def test_upload_checks_secret_before_reading_or_sending_file(tmp_path, monkeypatch):
    # A server stub rejects the secret; hash_file must never be reached.
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/auth/check"
        return httpx.Response(401, json={"detail": "Unauthorized"})

    calls = []
    client = httpx.Client(transport=httpx.MockTransport(handler))
    engine = UploadEngine(
        "http://server.test", "wrong", client=client, sleep=lambda _: None
    )
    def boom(*args, **kwargs):
        calls.append(1)
        raise AssertionError("file was read before auth passed")

    monkeypatch.setattr("yt_uploader_cli.engine.hash_file", boom)
    video = tmp_path / "video.mp4"
    video.write_bytes(b"data")
    with pytest.raises(AuthError):
        engine.upload(video, title="T", privacy="private")
    assert calls == []


def test_engine_rejects_missing_empty_and_non_regular_files(tmp_path):
    engine = UploadEngine("http://server.test", "secret", sleep=lambda _: None)
    try:
        with pytest.raises(Exception, match="Cannot read"):
            engine.upload(tmp_path / "missing.mp4", title="T", privacy="private")
        empty = tmp_path / "empty.mp4"
        empty.write_bytes(b"")
        with pytest.raises(Exception, match="empty"):
            engine.upload(empty, title="T", privacy="private")
        directory = tmp_path / "dir"
        directory.mkdir()
        with pytest.raises(Exception, match="not a regular file"):
            engine.upload(directory, title="T", privacy="private")
    finally:
        engine.close()


def test_engine_retries_when_hash_repeatedly_mismatches(monkeypatch, tmp_path):
    import httpx

    state = {"posts": 0, "patches": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/check":
            return httpx.Response(204)
        if request.method == "POST":
            state["posts"] += 1
            return httpx.Response(
                201,
                json={
                    "id": "job-1",
                    "status": "receiving",
                    "offset": 0,
                    "size": 4,
                    "privacy": "private",
                    "title": "T",
                },
            )
        if request.method == "PATCH":
            state["patches"] += 1
            return httpx.Response(
                200,
                json={"id": "job-1", "status": "receiving", "offset": 4, "size": 4},
            )
        if request.method == "GET":
            if state["patches"] == 0:
                return httpx.Response(
                    200,
                    json={"id": "job-1", "status": "receiving", "offset": 0, "size": 4},
                )
            # After each complete transfer the server reports a hash mismatch.
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "status": "receiving",
                    "offset": 0,
                    "size": 4,
                    "error": "The received file did not match its SHA-256 hash.",
                },
            )
        raise AssertionError(request)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    engine = UploadEngine(
        "http://server.test",
        "secret",
        client=client,
        sleep=lambda _: None,
        max_resets=2,
    )
    video = tmp_path / "v.bin"
    video.write_bytes(b"data")
    with pytest.raises(UploadRejected):
        engine.upload(video, title="T", privacy="private")
    assert state["posts"] == 1
    # Initial attempt plus two permitted resets.
    assert state["patches"] == 3
