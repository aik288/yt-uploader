from __future__ import annotations

import hashlib
import json
import os
import stat
import time

import httpx
import pytest
from typer.testing import CliRunner

from tests.support import LiveServer
from yt_uploader_cli import cli as cli_module
from yt_uploader_cli.config import config_path, save_server_url
from yt_uploader_cli.engine import UploadEngine, UploadRejected

runner = CliRunner()


def data_of(size: int, seed: bytes = b"cli") -> bytes:
    pattern = hashlib.sha256(seed).digest()
    return (pattern * (size // len(pattern) + 1))[:size]


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("YT_UPLOAD_URL", raising=False)
    monkeypatch.delenv("YT_UPLOAD_SECRET", raising=False)
    return tmp_path


def configure(live: LiveServer):
    save_server_url(live.base_url)


def fake_state(live: LiveServer) -> dict:
    with live.client() as c:
        return c.get("/fake/state").json()


def wait_state(live: LiveServer, predicate, timeout=5.0):
    return live.wait_until(lambda: predicate(fake_state(live)), timeout=timeout)


def test_config_command_stores_url_only_and_reprompts_on_invalid(env, monkeypatch):
    monkeypatch.setenv("YT_UPLOAD_SECRET", "never-written-secret")
    result = runner.invoke(
        cli_module.app,
        ["config"],
        input="not-a-url\nhttp://100.64.0.5:8765/\n",
    )
    assert result.exit_code == 0, result.output
    assert "must start with http://" in result.output
    assert "Saved server URL: http://100.64.0.5:8765" in result.output
    path = config_path()
    assert json.loads(path.read_text()) == {"server_url": "http://100.64.0.5:8765"}
    assert "never-written-secret" not in path.read_text()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600

    # The URL can also be passed directly.
    result = runner.invoke(cli_module.app, ["config", "https://yt.example.ts.net"])
    assert result.exit_code == 0
    assert json.loads(path.read_text()) == {"server_url": "https://yt.example.ts.net"}


def test_cli_upload_asks_metadata_without_privacy_default_and_verifies_before_safe(
    env, monkeypatch
):
    with LiveServer(env / "data") as live:
        configure(live)
        monkeypatch.setenv("YT_UPLOAD_SECRET", live.secret)
        video = env / "clip.mp4"
        video.write_bytes(data_of(2500))
        # Invalid name is re-prompted; privacy has no default so an empty answer
        # is rejected, and "public" is rejected before "unlisted" is accepted.
        result = runner.invoke(
            cli_module.app,
            ["upload", str(video)],
            input="bad <name>\n\nGood name\nA description\n\npublic\nunlisted\n",
        )
        assert result.exit_code == 0, result.output
        assert "Name must not contain < or >" in result.output
        assert "Name is required" in result.output
        assert "Privacy must be either private or unlisted" in result.output
        assert "Safe to close your laptop." in result.output
        assert live.secret not in result.output
        # Nothing is saved with the secret.
        assert live.secret not in config_path().read_text()

        with live.client() as c:
            jobs = c.get("/uploads").json()
            assert len(jobs) == 1
            job = jobs[0]
            assert job["title"] == "Good name"
            assert job["description"] == "A description"
            assert job["privacy"] == "unlisted"
            # The CLI only prints "Safe..." after the server has verified the
            # complete file; the job is never still receiving at that point.
            assert job["status"] != "receiving"
            live.wait_until(
                lambda: c.get(f"/uploads/{job['id']}").json()["status"] == "done"
            )
        state = fake_state(live)
        assert len(state["videos"]) == 1
        video_meta = state["videos"][0]
        assert video_meta["title"] == "Good name"
        assert video_meta["description"] == "A description"
        assert video_meta["privacy"] == "unlisted"


def test_cli_upload_resumes_partial_job_from_committed_offset(env, monkeypatch):
    data = data_of(8 * 1024 * 1024 + 1234, b"resume")
    with LiveServer(env / "data") as live:
        configure(live)
        monkeypatch.setenv("YT_UPLOAD_SECRET", live.secret)
        video = env / "big.mp4"
        video.write_bytes(data)
        with live.client() as c:
            created = c.post(
                "/uploads",
                json={
                    "filename": video.name,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "title": "Resumed",
                    "description": "",
                    "privacy": "private",
                },
            )
            assert created.status_code in (200, 201)
            upload_id = created.json()["id"]
            first = c.patch(
                f"/uploads/{upload_id}?offset=0",
                content=data[: 8 * 1024 * 1024],
                headers={"Content-Type": "application/octet-stream"},
            )
            assert first.status_code == 200
            assert first.json()["offset"] == 8 * 1024 * 1024

        result = runner.invoke(
            cli_module.app,
            ["upload", str(video)],
            input="Resumed\n\nprivate\n",
        )
        assert result.exit_code == 0, result.output
        assert "Safe to close your laptop." in result.output
        with live.client() as c:
            jobs = c.get("/uploads").json()
            assert len(jobs) == 1
            assert jobs[0]["id"] == upload_id
            assert jobs[0]["status"] != "receiving"
            live.wait_until(
                lambda: c.get(f"/uploads/{upload_id}").json()["status"] == "done"
            )
        state = fake_state(live)
        assert len(state["videos"]) == 1
        # Two chunks were needed for a 9 MiB file. The first range starts at 0
        # and the second at 8 MiB, so the already committed chunk was not resent.
        puts = [
            call
            for call in state["calls"]
            if call["service"] == "youtube" and call["method"] == "upload.put"
        ]
        assert len(puts) == 2
        assert puts[0]["detail"].startswith("0-8388608/")
        assert puts[1]["detail"].startswith("8388608-8389842/")
        assert len(state["sessions"]) == 1
        assert state["sessions"][0]["received"] == len(data)


def test_cli_upload_wrong_secret_sends_no_file_data_or_jobs(env, monkeypatch):
    with LiveServer(env / "data") as live:
        configure(live)
        monkeypatch.setenv("YT_UPLOAD_SECRET", "wrong-secret-0123456789")
        video = env / "private.mp4"
        video.write_bytes(data_of(1000))
        result = runner.invoke(
            cli_module.app,
            ["upload", str(video)],
            input="Secret test\n\nprivate\n",
        )
        assert result.exit_code == 1
        assert "Safe to close" not in result.output
        assert "rejected the upload secret" in result.output
        assert "wrong-secret" not in result.output
        with live.client() as c:
            assert c.get("/uploads").json() == []
            state = c.get("/fake/state").json()
            assert state["calls"] == []
        assert os.listdir(env / "data" / "videos") == []


def test_cli_rejects_secret_option_and_fails_cleanly_without_config(env, monkeypatch):
    video = env / "v.mp4"
    video.write_bytes(b"data")
    result = runner.invoke(cli_module.app, ["upload", str(video), "--secret", "abc"])
    assert result.exit_code != 0
    assert "No such option" in result.output

    result = runner.invoke(cli_module.app, ["status"])
    assert result.exit_code == 1
    assert "Run 'yt-up config' first" in result.output


def test_cli_status_retry_and_cancel_commands(env, monkeypatch):
    with LiveServer(env / "data", FAILURE_WARNING_SECONDS="1000") as live:
        configure(live)
        monkeypatch.setenv("YT_UPLOAD_SECRET", live.secret)
        with live.client() as c:
            assert c.post("/fake/config", json={"reject_videos": 1}).status_code == 200
        video = env / "rejected.mp4"
        video.write_bytes(data_of(1200, b"reject"))
        result = runner.invoke(
            cli_module.app,
            ["upload", "--title", "Rejected one", "--description", "", "--privacy", "private", str(video)],
        )
        # The worker may reject the video before the CLI finishes its status
        # check, in which case the CLI still reports safe-to-close (the server
        # verified the file) and exits 2 to flag the action-needed state.
        assert result.exit_code in (0, 2), result.output
        assert "Safe to close your laptop." in result.output
        with live.client() as c:
            upload_id = c.get("/uploads").json()[0]["id"]
            live.wait_until(
                lambda: c.get(f"/uploads/{upload_id}").json()["action_required"] is True
                and "reject"
                in (c.get(f"/uploads/{upload_id}").json()["error"] or "").lower()
            )

        # status shows the action-needed job with its id.
        result = runner.invoke(cli_module.app, ["status"])
        assert result.exit_code == 0, result.output
        assert upload_id in result.output
        assert "retry_wait" in result.output
        assert "ACTION NEEDED" in result.output
        assert "Rejected one" in result.output
        assert live.secret not in result.output

        # Clear the fake rejection, retry through the CLI, then wait for done.
        with live.client() as c:
            assert c.post("/fake/config", json={"reject_videos": 0}).status_code == 200
        result = runner.invoke(cli_module.app, ["retry", upload_id])
        assert result.exit_code == 0, result.output
        assert "Retry scheduled" in result.output
        with live.client() as c:
            live.wait_until(
                lambda: c.get(f"/uploads/{upload_id}").json()["status"] == "done"
            )
        result = runner.invoke(cli_module.app, ["status"])
        assert result.exit_code == 0, result.output
        assert "done" in result.output
        assert "https://youtu.be/" in result.output

        # A second rejected job can be cancelled through the CLI.
        with live.client() as c:
            assert c.post("/fake/config", json={"reject_videos": 1}).status_code == 200
        second = env / "second.mp4"
        second.write_bytes(data_of(1300, b"second"))
        result = runner.invoke(
            cli_module.app,
            ["upload", "--title", "Cancel me", "--description", "", "--privacy", "unlisted", str(second)],
        )
        assert result.exit_code in (0, 2), result.output
        with live.client() as c:
            second_id = [
                job["id"] for job in c.get("/uploads").json() if job["title"] == "Cancel me"
            ][0]
            live.wait_until(
                lambda: c.get(f"/uploads/{second_id}").json()["action_required"] is True
            )
        result = runner.invoke(cli_module.app, ["cancel", second_id])
        assert result.exit_code == 0, result.output
        assert "Cancelled upload" in result.output
        with live.client() as c:
            assert all(job["id"] != second_id for job in c.get("/uploads").json())
        assert not (env / "data" / "videos" / second_id).exists()


class DropFirstPatchResponse(httpx.BaseTransport):
    """Forwards a chunk to the server, then loses the response."""

    def __init__(self) -> None:
        self.inner = httpx.HTTPTransport()
        self.dropped = False

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        if request.method == "PATCH" and not self.dropped:
            self.dropped = True
            response.close()
            raise httpx.ReadError("simulated connection drop")
        return response

    def close(self) -> None:
        self.inner.close()


class CorruptFirstByte(httpx.BaseTransport):
    """Corrupts one byte of every PATCH body, simulating network corruption."""

    def __init__(self) -> None:
        self.inner = httpx.HTTPTransport()
        self.patches = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            self.patches += 1
            body = bytearray(request.read())
            body[0] ^= 0xFF
            headers = dict(request.headers)
            request = httpx.Request(
                request.method,
                request.url,
                headers=headers,
                content=bytes(body),
            )
        return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def test_engine_recovers_when_chunk_response_is_lost(env):
    data = data_of(200_000, b"lost")
    with LiveServer(env / "data") as live:
        client = httpx.Client(
            transport=DropFirstPatchResponse(), timeout=10, follow_redirects=False
        )
        engine = UploadEngine(
            live.base_url, live.secret, client=client, sleep=lambda _: None, poll_interval=0.02
        )
        video = env / "lost.mp4"
        video.write_bytes(data)
        progress = []
        job = engine.upload(
            video,
            title="Lost response",
            description="",
            privacy="private",
            on_progress=lambda phase, done, total: progress.append((phase, done, total)),
        )
        assert job["status"] != "receiving"
        assert any(phase == "hashing" for phase, _, _ in progress)
        assert any(phase == "uploading" for phase, _, _ in progress)
        with live.client() as c:
            live.wait_until(
                lambda: c.get(f"/uploads/{job['id']}").json()["status"] == "done"
            )
        state = fake_state(live)
        assert len(state["videos"]) == 1
        assert state["sessions"][0]["received"] == len(data)
        engine.close()


def test_corrupt_transfer_never_prints_safe_and_does_not_upload(env):
    data = data_of(5000, b"corrupt")
    with LiveServer(env / "data") as live:
        transport = CorruptFirstByte()
        client = httpx.Client(transport=transport, timeout=10, follow_redirects=False)
        engine = UploadEngine(
            live.base_url,
            live.secret,
            client=client,
            sleep=lambda _: None,
            poll_interval=0.02,
            max_resets=2,
        )
        video = env / "corrupt.mp4"
        video.write_bytes(data)
        with pytest.raises(UploadRejected) as raised:
            engine.upload(video, title="Corrupt", description="", privacy="private")
        assert "SHA-256" in str(raised.value)
        # Initial attempt plus two resets, then the engine gives up.
        assert transport.patches == 3
        state = fake_state(live)
        assert state["videos"] == []
        assert not any(
            call["service"] == "youtube" and call["method"] == "videos.insert"
            for call in state["calls"]
        )
        with live.client() as c:
            job = c.get("/uploads").json()[0]
            assert job["status"] == "receiving"
            assert job["offset"] == 0
            assert "SHA-256" in job["error"]
        # The server kept no partial bytes after the mismatch.
        assert os.listdir(env / "data" / "videos") == []
        engine.close()
