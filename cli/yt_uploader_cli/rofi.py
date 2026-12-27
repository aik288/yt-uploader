"""Rofi/Sway front end for yt-uploader.

The clipboard path is validated with ffprobe, metadata and the upload secret
are collected through rofi prompts, and the upload runs in this process through
the shared upload engine. The secret stays in memory and is never written or
passed to another process.
"""

from __future__ import annotations

import subprocess
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from .config import ConfigProblem, load_server_url
from .desktop import install_desktop
from .engine import (
    AuthError,
    EngineError,
    MetadataConflict,
    UploadEngine,
    UploadRejected,
    validate_description,
    validate_privacy,
    validate_title,
)

APP_NAME = "Upload Video"


class FrontEndError(Exception):
    """A user-facing front-end problem (shown in a notification)."""


class Cancelled(Exception):
    """The user dismissed a rofi prompt."""


class ToolRunner:
    def run(
        self,
        args: list[str],
        *,
        input_text: str | None = None,
        timeout: float = 30.0,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                args,
                input=input_text,
                text=True,
                capture_output=True,
                shell=False,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError:
            raise FrontEndError(f"Required tool not found: {args[0]}") from None
        except subprocess.TimeoutExpired:
            raise FrontEndError(f"{args[0]} timed out") from None
        except OSError as exc:
            raise FrontEndError(f"Could not run {args[0]}: {exc.strerror or exc}") from None


def parse_clipboard(content: str) -> Path:
    """Extract one local file path from text/uri-list or a plain path."""
    lines = [line.strip() for line in content.splitlines()]
    lines = [line for line in lines if line and not line.startswith("#")]
    if not lines:
        raise FrontEndError("The clipboard does not contain a video file path")
    candidate = lines[0]
    parsed = urllib.parse.urlsplit(candidate)
    if parsed.scheme == "file":
        if parsed.netloc not in {"", "localhost"}:
            raise FrontEndError("The clipboard file URI is not on this computer")
        path_text = urllib.parse.unquote(parsed.path)
        if not path_text:
            raise FrontEndError("The clipboard file URI has no path")
    elif parsed.scheme and len(parsed.scheme) > 1:
        raise FrontEndError("The clipboard does not contain a local video file")
    else:
        path_text = candidate
    return Path(path_text).expanduser()


def clipboard_path(runner: ToolRunner) -> Path:
    mime_types: set[str] = set()
    listed = runner.run(["wl-paste", "--list-types"])
    if listed.returncode == 0:
        mime_types = {line.strip() for line in listed.stdout.splitlines() if line.strip()}
    if "text/uri-list" in mime_types:
        result = runner.run(["wl-paste", "--no-newline", "--type", "text/uri-list"])
    else:
        result = runner.run(["wl-paste", "--no-newline"])
    if result.returncode != 0:
        raise FrontEndError("Could not read the clipboard")
    return parse_clipboard(result.stdout)


def validate_video(path: Path, runner: ToolRunner) -> None:
    if not path.exists():
        raise FrontEndError(f"File not found: {path}")
    if not path.is_file():
        raise FrontEndError(f"Not a regular file: {path}")
    if path.stat().st_size <= 0:
        raise FrontEndError(f"File is empty: {path}")
    result = runner.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ]
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        message = detail[-1] if detail else "ffprobe could not read the file"
        raise FrontEndError(f"Not a usable video file: {message}")
    if "video" not in {line.strip() for line in result.stdout.splitlines()}:
        raise FrontEndError("Not a usable video file: no video stream found")


class RofiPrompter:
    def __init__(self, runner: ToolRunner):
        self.runner = runner

    def _dmenu(
        self,
        prompt: str,
        *,
        password: bool = False,
        message: str | None = None,
    ) -> str:
        args = ["rofi", "-dmenu", "-p", prompt]
        if password:
            args.append("-password")
        if message:
            args.extend(["-mesg", message])
        result = self.runner.run(args, timeout=180.0)
        if result.returncode != 0:
            raise Cancelled()
        return result.stdout[:-1] if result.stdout.endswith("\n") else result.stdout

    def ask_name(self) -> str:
        error: str | None = None
        while True:
            value = self._dmenu("Name", message=error)
            try:
                return validate_title(value)
            except ValueError as exc:
                error = str(exc)

    def ask_description(self) -> str:
        error: str | None = None
        while True:
            value = self._dmenu("Description (optional)", message=error)
            try:
                return validate_description(value)
            except ValueError as exc:
                error = str(exc)

    def ask_privacy(self) -> str:
        error: str | None = "Choose private or unlisted"
        while True:
            value = self._dmenu("Privacy (private or unlisted)", message=error)
            try:
                return validate_privacy(value.strip())
            except ValueError as exc:
                error = str(exc)

    def ask_secret(self) -> str:
        error: str | None = None
        while True:
            value = self._dmenu("Upload secret", password=True, message=error)
            if value:
                return value
            error = "The upload secret is required"


class Notifier:
    """Keep one desktop notification updated via --print-id/--replace-id."""

    def __init__(self, runner: ToolRunner):
        self.runner = runner
        self.notification_id: str | None = None
        self.enabled = True

    def update(self, summary: str, body: str, *, urgency: str = "normal") -> None:
        if not self.enabled:
            return
        args = ["notify-send", "--app-name", APP_NAME, "--urgency", urgency]
        if self.notification_id is None:
            args.extend(["--print-id", summary, body])
        else:
            args.extend(["--replace-id", self.notification_id, summary, body])
        try:
            result = subprocess.run(
                args,
                text=True,
                capture_output=True,
                shell=False,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            self.enabled = False
            return
        if result.returncode != 0:
            if self.notification_id is not None:
                self.enabled = False
            return
        if self.notification_id is None:
            printed = result.stdout.strip()
            if printed:
                self.notification_id = printed


def _progress_notifier(notifier: Notifier, title: str):
    state: dict[str, Any] = {"phase": None, "percent": -1, "last_time": 0.0}

    def progress(phase: str, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else 100
        now = time.monotonic()
        changed_phase = phase != state["phase"]
        milestone = percent == 100 or percent >= state["percent"] + 20
        if not changed_phase and not milestone and now - state["last_time"] < 1.0:
            return
        if not changed_phase and phase == "uploading" and percent < 100 and now - state["last_time"] < 1.0:
            return
        state["phase"] = phase
        state["percent"] = percent
        state["last_time"] = now
        if phase == "hashing":
            notifier.update(
                "Preparing video", f"{title} — checking the file... {percent}%"
            )
        elif phase == "uploading":
            notifier.update(
                "Uploading video", f"{title} — sending to the server... {percent}%"
            )
        elif phase == "verifying":
            notifier.update(
                "Uploading video", f"{title} — the server is verifying the file..."
            )

    return progress


def run_front_end(
    *,
    runner: ToolRunner | None = None,
    notifier: Notifier | None = None,
) -> int:
    tool = runner or ToolRunner()
    note = notifier or Notifier(tool)
    try:
        path = clipboard_path(tool)
        validate_video(path, tool)
        try:
            url = load_server_url()
        except ConfigProblem as exc:
            raise FrontEndError(f"Configuration error: {exc}") from None
        if url is None:
            raise FrontEndError("No server URL configured. Run 'yt-up config' first.")
        prompts = RofiPrompter(tool)
        title = prompts.ask_name()
        description = prompts.ask_description()
        privacy = prompts.ask_privacy()
        secret = prompts.ask_secret()
    except Cancelled:
        return 130
    except FrontEndError as exc:
        note.update("Upload failed", str(exc), urgency="critical")
        return 1
    except ConfigProblem as exc:
        note.update("Upload failed", f"Configuration error: {exc}", urgency="critical")
        return 1

    engine = UploadEngine(url, secret, poll_interval=0.3)
    try:
        job = engine.upload(
            path,
            title=title,
            description=description,
            privacy=privacy,
            on_progress=_progress_notifier(note, title),
        )
    except AuthError as exc:
        note.update("Upload failed", str(exc), urgency="critical")
        return 1
    except MetadataConflict as exc:
        note.update(
            "Upload not started",
            f"{title} is already on the server with different settings.",
            urgency="normal",
        )
        return 1
    except (UploadRejected, EngineError) as exc:
        note.update("Upload failed", str(exc), urgency="critical")
        return 1
    finally:
        engine.close()

    status = job.get("status")
    if status == "done":
        body = f"{title} — uploaded as {privacy}"
        if job.get("youtube_url"):
            body += f"\n{job['youtube_url']}"
        note.update("Uploaded to YouTube", body)
        return 0
    if job.get("action_required"):
        note.update(
            "Upload needs attention",
            f"{title}: {job.get('error') or 'open yt-up status'}",
            urgency="critical",
        )
        return 2
    note.update(
        "Upload queued",
        f"{title} — verified by the server and uploading to YouTube as {privacy}.",
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--install-desktop"]:
        target = install_desktop()
        print(f"Installed {target}")
        return 0
    if args:
        print("usage: upload-vid [--install-desktop]", file=sys.stderr)
        return 2
    return run_front_end()


if __name__ == "__main__":
    raise SystemExit(main())
