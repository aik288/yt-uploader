from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests.rofi_stubs import install_stubs, read_tool_log
from tests.support import LiveServer
from yt_uploader_cli import desktop, rofi
from yt_uploader_cli.config import save_server_url


def data_of(size: int, seed: bytes = b"rofi") -> bytes:
    pattern = hashlib.sha256(seed).digest()
    return (pattern * (size // len(pattern) + 1))[:size]


class RofiHarness:
    def __init__(self, tmp_path: Path, monkeypatch):
        self.tmp_path = tmp_path
        self.monkeypatch = monkeypatch
        self.bin_dir = tmp_path / "bin"
        install_stubs(self.bin_dir)
        self.log_path = tmp_path / "tools.log"
        self.rofi_file = tmp_path / "rofi.json"
        self.rofi_state = tmp_path / "rofi.state"
        monkeypatch.setenv("PATH", f"{self.bin_dir}:{os.environ.get('PATH', '')}")
        monkeypatch.setenv("STUB_LOG", str(self.log_path))
        monkeypatch.setenv("STUB_ROFI_FILE", str(self.rofi_file))
        monkeypatch.setenv("STUB_ROFI_STATE", str(self.rofi_state))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("YT_UPLOAD_URL", raising=False)
        monkeypatch.delenv("YT_UPLOAD_SECRET", raising=False)

    def clipboard(self, content: str, types: str = "text/plain", types_code: int = 0, content_code: int = 0):
        self.monkeypatch.setenv("STUB_WL_CONTENT", content)
        self.monkeypatch.setenv("STUB_WL_TYPES", types)
        self.monkeypatch.setenv("STUB_WL_TYPES_CODE", str(types_code))
        self.monkeypatch.setenv("STUB_WL_CONTENT_CODE", str(content_code))

    def ffprobe(self, out: str = "video\n", code: int = 0, err: str = ""):
        self.monkeypatch.setenv("STUB_FFPROBE_OUT", out)
        self.monkeypatch.setenv("STUB_FFPROBE_CODE", str(code))
        self.monkeypatch.setenv("STUB_FFPROBE_ERR", err)

    def rofi_responses(self, responses: list[dict]):
        self.rofi_file.write_text(json.dumps(responses), encoding="utf-8")
        if self.rofi_state.exists():
            self.rofi_state.unlink()

    def log(self) -> list[dict]:
        return read_tool_log(self.log_path)

    def tool(self, name: str) -> list[dict]:
        return [entry for entry in self.log() if entry["tool"] == name]


@pytest.fixture
def tools(tmp_path, monkeypatch):
    harness = RofiHarness(tmp_path, monkeypatch)
    harness.ffprobe()
    return harness


def make_video(tmp_path: Path, name: str = "clip.mp4", data: bytes | None = None) -> Path:
    path = tmp_path / name
    path.write_bytes(data if data is not None else data_of(2400))
    return path


def configure_server(tools: RofiHarness, live: LiveServer) -> None:
    save_server_url(live.base_url)


def test_rofi_reads_uri_list_decodes_path_and_updates_one_notification(tools, tmp_path):
    video = make_video(tmp_path, "My Clip.mp4", data_of(2600, b"uri"))
    with LiveServer(tmp_path / "data") as live:
        configure_server(tools, live)
        tools.clipboard(
            f"# comment line\n{video.as_uri()}\ntext/plain\n",
            types="text/uri-list\ntext/plain;charset=utf-8",
        )
        tools.rofi_responses(
            [
                {"out": "Rofi title\n"},
                {"out": "Rofi description\n"},
                {"out": "unlisted\n"},
                {"out": f"{live.secret}\n"},
            ]
        )
        assert rofi.run_front_end() == 0

        wl_calls = tools.tool("wl-paste")
        assert wl_calls[0]["args"] == ["--list-types"]
        assert wl_calls[1]["args"] == ["--no-newline", "--type", "text/uri-list"]

        probe_calls = tools.tool("ffprobe")
        assert len(probe_calls) == 1
        probe_args = probe_calls[0]["args"]
        assert probe_args[0:2] == ["-v", "error"]
        assert probe_args[-1] == str(video)
        assert "v:0" in probe_args

        rofi_calls = tools.tool("rofi")
        assert [call["args"][call["args"].index("-p") + 1] for call in rofi_calls] == [
            "Name",
            "Description (optional)",
            "Privacy (private or unlisted)",
            "Upload secret",
        ]
        assert "-password" in rofi_calls[3]["args"]
        for call in rofi_calls[:3]:
            assert "-password" not in call["args"]
        # Privacy prompt has no default value in its text and uses dmenu.
        assert "default" not in " ".join(rofi_calls[2]["args"]).lower()

        notify_calls = tools.tool("notify-send")
        assert len(notify_calls) >= 3
        assert "--print-id" in notify_calls[0]["args"]
        assert "--replace-id" in notify_calls[1]["args"]
        for call in notify_calls[1:]:
            assert "--print-id" not in call["args"]
            idx = call["args"].index("--replace-id")
            assert call["args"][idx + 1] == "4242"
        # Every invocation updated the single notification id.
        assert all(call["args"].count("4242") == 0 for call in notify_calls[:1])
        final_args = notify_calls[-1]["args"]
        assert "Upload" in " ".join(final_args)
        assert any("Rofi title" in arg for arg in final_args)
        joined_log = json.dumps(tools.log())
        assert live.secret not in joined_log
        assert live.secret not in "\n".join(
            arg for call in tools.log() for arg in call["args"]
        )

        with live.client() as c:
            jobs = c.get("/uploads").json()
            assert len(jobs) == 1
            job = jobs[0]
            assert job["title"] == "Rofi title"
            assert job["description"] == "Rofi description"
            assert job["privacy"] == "unlisted"
            assert job["status"] != "receiving"
            live.wait_until(
                lambda: c.get(f"/uploads/{job['id']}").json()["status"] == "done"
            )
        state = live.client()
        fake = state.get("/fake/state").json()
        state.close()
        assert len(fake["videos"]) == 1
        assert fake["videos"][0]["title"] == "Rofi title"
        assert fake["videos"][0]["privacy"] == "unlisted"
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_rofi_plain_path_and_reprompts_invalid_title_and_privacy(tools, tmp_path):
    video = make_video(tmp_path, "plain.mp4")
    with LiveServer(tmp_path / "data") as live:
        configure_server(tools, live)
        tools.clipboard(f"{video}\n", types="text/plain;charset=utf-8")
        tools.rofi_responses(
            [
                {"out": "bad <title>\n"},
                {"out": "Good title\n"},
                {"out": "\n"},
                {"out": "public\n"},
                {"out": "private\n"},
                {"out": f"{live.secret}\n"},
            ]
        )
        assert rofi.run_front_end() == 0
        wl_calls = tools.tool("wl-paste")
        assert wl_calls[1]["args"] == ["--no-newline"]
        assert all("--type" not in call["args"] for call in wl_calls)
        rofi_calls = tools.tool("rofi")
        # Name: invalid then valid. The re-prompt carries a -mesg explanation.
        assert "-mesg" in rofi_calls[1]["args"]
        name_error = rofi_calls[1]["args"][rofi_calls[1]["args"].index("-mesg") + 1]
        assert "must not contain < or >" in name_error
        privacy_prompts = [
            call["args"]
            for call in rofi_calls
            if "Privacy (private or unlisted)" in call["args"]
        ]
        assert len(privacy_prompts) == 2
        assert "-mesg" in privacy_prompts[1]
        with live.client() as c:
            job = c.get("/uploads").json()[0]
            assert job["title"] == "Good title"
            assert job["description"] == ""
            assert job["privacy"] == "private"


@pytest.mark.parametrize("cancel_index", [0, 1, 2, 3])
def test_rofi_escape_at_any_prompt_cancels_without_upload(tools, tmp_path, cancel_index):
    video = make_video(tmp_path)
    with LiveServer(tmp_path / "data") as live:
        configure_server(tools, live)
        tools.clipboard(f"{video}\n")
        responses = [
            {"out": "Title\n"},
            {"out": "Desc\n"},
            {"out": "private\n"},
            {"out": f"{live.secret}\n"},
        ]
        responses[cancel_index] = {"code": 1, "out": ""}
        tools.rofi_responses(responses)
        assert rofi.run_front_end() == 130
        assert len(tools.tool("rofi")) == cancel_index + 1
        assert tools.tool("notify-send") == []
        with live.client() as c:
            assert c.get("/uploads").json() == []
            assert c.get("/fake/state").json()["calls"] == []
        assert os.listdir(tmp_path / "data" / "videos") == []


@pytest.mark.parametrize(
    ("out", "code", "err", "expected"),
    [
        ("", 1, "moov atom not found\n", "Not a usable video file: moov atom not found"),
        ("audio\n", 0, "", "no video stream"),
    ],
)
def test_rofi_ffprobe_validation_failure_notifies_and_never_prompts(
    tools, tmp_path, out, code, err, expected
):
    video = make_video(tmp_path)
    tools.clipboard(f"{video}\n")
    tools.ffprobe(out=out, code=code, err=err)
    assert rofi.run_front_end() == 1
    assert len(tools.tool("ffprobe")) == 1
    assert tools.tool("rofi") == []
    notify = tools.tool("notify-send")
    assert len(notify) == 1
    args = notify[0]["args"]
    assert "--print-id" in args
    assert "Upload failed" in args
    assert any(expected in arg for arg in args)
    assert "critical" in args


def test_rofi_missing_or_empty_clipboard_is_reported(tools, tmp_path):
    tools.clipboard("", types="text/plain")
    assert rofi.run_front_end() == 1
    assert tools.tool("ffprobe") == []
    notify = tools.tool("notify-send")
    assert len(notify) == 1
    assert any("clipboard" in arg.lower() for arg in notify[0]["args"])

    # A nonexistent plain path is caught after parsing, before ffprobe/prompts.
    tools.log_path.unlink()
    tools.clipboard(f"{tmp_path / 'missing.mp4'}\n")
    assert rofi.run_front_end() == 1
    assert tools.tool("ffprobe") == []
    assert tools.tool("rofi") == []
    assert any("File not found" in arg for arg in tools.tool("notify-send")[0]["args"])


def test_rofi_wrong_secret_fails_before_data_and_never_leaks_secret(tools, tmp_path):
    video = make_video(tmp_path)
    with LiveServer(tmp_path / "data") as live:
        configure_server(tools, live)
        tools.clipboard(f"{video}\n")
        tools.rofi_responses(
            [
                {"out": "Title\n"},
                {"out": "\n"},
                {"out": "private\n"},
                {"out": "wrong-secret-0123456789\n"},
            ]
        )
        assert rofi.run_front_end() == 1
        notify = tools.tool("notify-send")
        assert len(notify) == 1
        args = notify[0]["args"]
        assert "Upload failed" in args
        assert any("rejected the upload secret" in arg for arg in args)
        all_args = "\n".join(arg for call in tools.log() for arg in call["args"])
        assert "wrong-secret" not in all_args
        with live.client() as c:
            assert c.get("/uploads").json() == []
            assert c.get("/fake/state").json()["calls"] == []
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_rofi_metadata_conflict_notifies_without_second_upload(tools, tmp_path):
    video = make_video(tmp_path)
    data = video.read_bytes()
    with LiveServer(tmp_path / "data") as live:
        configure_server(tools, live)
        # Seed an existing job for this file with different metadata.
        from yt_uploader_cli.engine import UploadEngine

        with UploadEngine(live.base_url, live.secret) as engine:
            first = engine.upload(
                video, title="Original", description="", privacy="private"
            )
        tools.clipboard(f"{video}\n")
        tools.rofi_responses(
            [
                {"out": "Different\n"},
                {"out": "\n"},
                {"out": "unlisted\n"},
                {"out": f"{live.secret}\n"},
            ]
        )
        assert rofi.run_front_end() == 1
        notify = tools.tool("notify-send")[-1]["args"]
        assert "Upload not started" in notify
        assert any("different settings" in arg for arg in notify)
        with live.client() as c:
            jobs = c.get("/uploads").json()
            assert [job["id"] for job in jobs] == [first["id"]]
            assert jobs[0]["title"] == "Original"
            assert len(c.get("/fake/state").json()["videos"]) <= 1
    assert hashlib.sha256(data).hexdigest()


def test_rofi_converts_auth_paused_job_to_action_needed_notification(tools, tmp_path):
    video = make_video(tmp_path)
    with LiveServer(tmp_path / "data", FAILURE_WARNING_SECONDS="1000") as live:
        configure_server(tools, live)
        with live.client() as c:
            assert c.post("/fake/config", json={"revoked": 1}).status_code == 200
        tools.clipboard(f"{video}\n")
        tools.rofi_responses(
            [
                {"out": "Needs action\n"},
                {"out": "\n"},
                {"out": "private\n"},
                {"out": f"{live.secret}\n"},
            ]
        )
        code = rofi.run_front_end()
        assert code in (0, 2)
        # Wait for the auth failure to record action-needed on the server.
        with live.client() as c:
            upload_id = c.get("/uploads").json()[0]["id"]
            live.wait_until(
                lambda: c.get(f"/uploads/{upload_id}").json()["action_required"] is True
            )
        notify = tools.tool("notify-send")
        assert "--print-id" in notify[0]["args"]
        assert "--replace-id" in notify[-1]["args"]
        assert notify[-1]["args"][notify[-1]["args"].index("--replace-id") + 1] == "4242"


def test_desktop_installer_uses_absolute_exec_and_terminal_false(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    target = desktop.install_desktop(executable=Path("/opt/tools/upload-vid"))
    assert target == tmp_path / "share" / "applications" / "upload-vid.desktop"
    text = target.read_text()
    assert "Exec=/opt/tools/upload-vid\n" in text
    assert "Terminal=false\n" in text
    assert "Type=Application\n" in text
    assert stat.S_IMODE(target.stat().st_mode) == 0o644

    # Paths with spaces stay absolute and are quoted for the desktop Exec key.
    quoted = desktop.desktop_entry(Path("/opt/my tools/upload-vid"))
    assert 'Exec="/opt/my tools/upload-vid"\n' in quoted

    # The installed console entry point handles --install-desktop itself.
    monkeypatch.setenv("PATH", f"{Path(sys.executable).parent}:{os.environ.get('PATH', '')}")
    script = Path(__file__).resolve().parents[2] / "scripts" / "install-desktop.sh"
    result = subprocess.run(
        [str(script)], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stderr
    installed = tmp_path / "share" / "applications" / "upload-vid.desktop"
    text = installed.read_text()
    exec_line = next(line for line in text.splitlines() if line.startswith("Exec="))
    assert exec_line == f"Exec={Path(sys.executable).parent / 'upload-vid'}\n".rstrip("\n")
    assert "Terminal=false" in text
