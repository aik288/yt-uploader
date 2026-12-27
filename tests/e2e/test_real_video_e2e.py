from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.rofi_stubs import install_stubs
from tests.support import LiveServer
from yt_uploader_cli.config import save_server_url

pytestmark = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None,
    reason="ffmpeg and ffprobe are required for real generated-video E2E",
)


@pytest.fixture
def real_video(tmp_path: Path) -> Path:
    video = tmp_path / "generated clip.mp4"
    result = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=64x48:rate=5",
            "-t",
            "0.4",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(video),
        ],
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert video.stat().st_size > 0
    return video


def test_installed_yt_up_cli_uploads_real_generated_video_over_http(tmp_path, real_video):
    executable = shutil.which("yt-up")
    if executable is None:
        candidate = Path(sys.executable).parent / "yt-up"
        if candidate.exists():
            executable = str(candidate)
    assert executable is not None, "yt-up console entry point is not installed"
    assert os.access(executable, os.X_OK)

    with LiveServer(tmp_path / "data") as live:
        env = dict(os.environ)
        env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
        env["YT_UPLOAD_URL"] = live.base_url
        env["YT_UPLOAD_SECRET"] = live.secret
        command = [executable, str(real_video)]
        result = subprocess.run(
            command,
            input="Real Video Title\nA description from the real CLI\nunlisted\n",
            text=True,
            capture_output=True,
            env=env,
            cwd=tmp_path,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Safe to close your laptop." in result.stdout
        assert live.secret not in result.stdout
        assert live.secret not in result.stderr
        assert live.secret not in " ".join(command)

        with live.client() as client:
            jobs = client.get("/uploads").json()
            assert len(jobs) == 1
            job = jobs[0]
            assert job["title"] == "Real Video Title"
            assert job["description"] == "A description from the real CLI"
            assert job["privacy"] == "unlisted"
            assert job["size"] == real_video.stat().st_size
            assert job["status"] != "receiving"
            live.wait_until(
                lambda: client.get(f"/uploads/{job['id']}").json()["status"] == "done",
                timeout=10,
            )
            fake = client.get("/fake/state").json()
            assert len(fake["videos"]) == 1
            assert fake["videos"][0]["title"] == "Real Video Title"
            assert fake["videos"][0]["description"] == "A description from the real CLI"
            assert fake["videos"][0]["privacy"] == "unlisted"
        # The laptop copy stays in place; only the server copy is deleted.
        assert real_video.exists()
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_rofi_front_end_validates_real_video_with_real_ffprobe(tmp_path, monkeypatch, real_video):
    from yt_uploader_cli import rofi

    bin_dir = tmp_path / "bin"
    install_stubs(bin_dir)
    # Replace the stubbed ffprobe with the real binary, keeping wl-paste/rofi/
    # notify-send as controlled stubs.
    real_ffprobe = shutil.which("ffprobe")
    assert real_ffprobe is not None
    (bin_dir / "ffprobe").unlink()
    (bin_dir / "ffprobe").symlink_to(real_ffprobe)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "tools.log"))
    monkeypatch.setenv("STUB_ROFI_FILE", str(tmp_path / "rofi.json"))
    monkeypatch.setenv("STUB_ROFI_STATE", str(tmp_path / "rofi.state"))
    monkeypatch.setenv("STUB_WL_CONTENT", f"{real_video}\n")
    monkeypatch.setenv("STUB_WL_TYPES", "text/plain;charset=utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("YT_UPLOAD_URL", raising=False)
    monkeypatch.delenv("YT_UPLOAD_SECRET", raising=False)

    with LiveServer(tmp_path / "data") as live:
        save_server_url(live.base_url)
        (tmp_path / "rofi.json").write_text(
            '[' + ",".join(
                [
                    '{"out": "Rofi Real Video\\n"}',
                    '{"out": ""}',
                    '{"out": "private\\n"}',
                    '{"out": "' + live.secret + '\\n"}',
                ]
            ) + "]",
            encoding="utf-8",
        )
        assert rofi.run_front_end() == 0
        with live.client() as client:
            jobs = client.get("/uploads").json()
            assert len(jobs) == 1
            job = jobs[0]
            assert job["size"] == real_video.stat().st_size
            assert job["privacy"] == "private"
            live.wait_until(
                lambda: client.get(f"/uploads/{job['id']}").json()["status"] == "done",
                timeout=10,
            )
            fake = client.get("/fake/state").json()
            assert len(fake["videos"]) == 1
            assert fake["videos"][0]["privacy"] == "private"


def test_rofi_real_ffprobe_rejects_non_video_file(tmp_path, monkeypatch):
    from yt_uploader_cli import rofi

    fake_video = tmp_path / "not-video.mp4"
    fake_video.write_text("this is not a video\n", encoding="utf-8")

    bin_dir = tmp_path / "bin"
    install_stubs(bin_dir)
    real_ffprobe = shutil.which("ffprobe")
    assert real_ffprobe is not None
    (bin_dir / "ffprobe").unlink()
    (bin_dir / "ffprobe").symlink_to(real_ffprobe)

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("STUB_LOG", str(tmp_path / "tools.log"))
    monkeypatch.setenv("STUB_ROFI_FILE", str(tmp_path / "rofi.json"))
    monkeypatch.setenv("STUB_ROFI_STATE", str(tmp_path / "rofi.state"))
    monkeypatch.setenv("STUB_WL_CONTENT", f"{fake_video}\n")
    monkeypatch.setenv("STUB_WL_TYPES", "text/plain")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("YT_UPLOAD_URL", raising=False)
    monkeypatch.delenv("YT_UPLOAD_SECRET", raising=False)

    assert rofi.run_front_end() == 1
    assert not (tmp_path / "rofi.json").exists()
    notifications = [
        line
        for line in (tmp_path / "tools.log").read_text(encoding="utf-8").splitlines()
        if '"notify-send"' in line
    ]
    assert len(notifications) == 1
    assert "Not a usable video file" in notifications[0]
