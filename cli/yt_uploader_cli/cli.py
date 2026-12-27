from __future__ import annotations

import getpass
import os
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Optional

import typer

from .config import (
    ENV_SECRET,
    ConfigProblem,
    display_config_path,
    load_server_url,
    normalize_server_url,
    save_server_url,
)
from .engine import (
    AuthError,
    DESCRIPTION_MAX,
    EngineError,
    MetadataConflict,
    RateLimited,
    TITLE_MAX,
    UploadEngine,
    UploadRejected,
    validate_description,
    validate_privacy,
    validate_title,
)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=False,
    help="Upload videos to the yt-uploader server over Tailscale.",
)
KNOWN_COMMANDS = {"upload", "config", "status", "retry", "cancel"}


class CliProblem(Exception):
    pass


def get_upload_secret(prompt: Callable[[str], str] = getpass.getpass) -> str:
    """Return the secret from the environment or a hidden prompt; never argv."""
    env_value = os.environ.get(ENV_SECRET)
    if env_value:
        return env_value
    try:
        secret = prompt("Upload secret: ")
    except (EOFError, KeyboardInterrupt):
        raise CliProblem("No upload secret entered") from None
    if not secret:
        raise CliProblem("An upload secret is required")
    return secret


def _require_server_url() -> str:
    url = load_server_url()
    if url is None:
        raise CliProblem(
            "No server URL is configured. Run 'yt-up config' first."
        )
    return url


def _ask_title() -> str:
    while True:
        value = typer.prompt("Name", default="", show_default=False)
        try:
            return validate_title(value)
        except ValueError as exc:
            typer.echo(str(exc), err=True)


def _ask_description() -> str:
    while True:
        value = typer.prompt(
            "Description (optional, press Enter to skip)", default="", show_default=False
        )
        try:
            return validate_description(value)
        except ValueError as exc:
            typer.echo(str(exc), err=True)


def _ask_privacy() -> str:
    # Deliberately no default: the user must choose private or unlisted.
    while True:
        value = typer.prompt(
            "Privacy (private or unlisted)", default="", show_default=False
        )
        try:
            return validate_privacy(value)
        except ValueError as exc:
            typer.echo(str(exc), err=True)


def _make_progress():
    state = {"phase": None, "percent": -1, "line_open": False}
    is_tty = sys.stderr.isatty()

    def emit(text: str) -> None:
        if is_tty:
            typer.echo("\r" + text.ljust(60), nl=False, err=True)
            state["line_open"] = True
        else:
            typer.echo(text, err=True)

    def progress(phase: str, done: int, total: int) -> None:
        percent = int(done * 100 / total) if total else 0
        if phase != state["phase"]:
            state["phase"] = phase
            state["percent"] = -1
            if phase == "hashing":
                emit("Hashing file...")
            elif phase == "uploading":
                emit("Sending to server...")
            elif phase == "verifying":
                emit("Waiting for the server to verify the file...")
        if phase == "hashing" and percent != state["percent"] and (
            percent >= state["percent"] + 10 or percent == 100
        ):
            state["percent"] = percent
            emit(f"Hashing file... {percent}%")
        elif phase == "uploading" and (
            done == total
            or state["percent"] < 0
            or done * 100 // total >= state["percent"] + 1
        ):
            state["percent"] = done * 100 // total
            if done == total or state["percent"] % 10 == 0:
                emit(f"Sending to server... {done * 100 // total}%")

    def finish() -> None:
        if state["line_open"]:
            typer.echo(err=True)
            state["line_open"] = False

    return progress, finish


def _print_status_lines(job: dict[str, Any]) -> None:
    percent = int(int(job.get("offset") or 0) * 100 / int(job.get("size") or 1))
    typer.echo(f"{job.get('id', '?')}  {job.get('status', '?'):10}  "
               f"{job.get('privacy', '?'):8}  {percent:3d}%  {job.get('title', '')}")
    if job.get("action_required"):
        typer.echo(f"    ACTION NEEDED: {job.get('error') or 'see server status'}")
    elif job.get("error"):
        typer.echo(f"    Note: {job.get('error')}")
    if job.get("youtube_url"):
        typer.echo(f"    {job['youtube_url']}")


def _report_verified_job(job: dict[str, Any]) -> int:
    # Called strictly after the server reports the complete file as verified.
    typer.echo("Safe to close your laptop.")
    status = job.get("status")
    if status == "done":
        typer.echo(
            f"Uploaded to YouTube as {job.get('privacy')}: {job.get('title')}"
        )
        if job.get("youtube_url"):
            typer.echo(str(job["youtube_url"]))
        return 0
    if job.get("action_required"):
        typer.echo(f"Action needed: {job.get('error') or 'open yt-up status'}")
        typer.echo(f"After fixing it, run: yt-up retry {job.get('id')}")
        return 2
   
    typer.echo(
        "The server verified the file and continues the YouTube upload on its own."
    )
    if status == "retry_wait" and job.get("error"):
        typer.echo(f"Current upload issue: {job['error']}")
    typer.echo(f"Check progress later with: yt-up status")
    return 0


def _run_upload(
    video: Path,
    *,
    title: Optional[str] = None,
    description: Optional[str] = None,
    privacy: Optional[str] = None,
) -> int:
    url = _require_server_url()
    try:
        stat = video.stat()
    except OSError as exc:
        raise CliProblem(f"Cannot read {video}: {exc.strerror or exc}") from None
    if not video.is_file():
        raise CliProblem(f"{video} is not a regular file")
    if stat.st_size <= 0:
        raise CliProblem(f"{video} is empty")

    if title is None:
        title = _ask_title()
    else:
        try:
            title = validate_title(title)
        except ValueError as exc:
            raise CliProblem(str(exc)) from None
    if description is None:
        description = _ask_description()
    else:
        try:
            description = validate_description(description)
        except ValueError as exc:
            raise CliProblem(str(exc)) from None
    if privacy is None:
        privacy = _ask_privacy()
    else:
        try:
            privacy = validate_privacy(privacy)
        except ValueError as exc:
            raise CliProblem(str(exc)) from None

    secret = get_upload_secret()
    progress, finish = _make_progress()
    with UploadEngine(url, secret) as engine:
        # The engine checks the secret before reading or sending file data.
        typer.echo(f"Checking server at {url} ...")
        try:
            engine.check_auth()
        except AuthError as exc:
            raise CliProblem(str(exc)) from None
        try:
            job = engine.upload(
                video,
                title=title,
                description=description,
                privacy=privacy,
                on_progress=progress,
            )
        finally:
            finish()
    return _report_verified_job(job)


@app.command("upload")
def upload_command(
    video: Path = typer.Argument(..., help="Video file to upload"),
    title: Optional[str] = typer.Option(None, "--title", help="Video name (prompted if omitted)"),
    description: Optional[str] = typer.Option(
        None, "--description", help="Optional description (prompted if omitted)"
    ),
    privacy: Optional[str] = typer.Option(
        None, "--privacy", help="private or unlisted (prompted if omitted)"
    ),
) -> None:
    """Upload a video file, resuming automatically if interrupted."""
    code = _handle(lambda: _run_upload(video, title=title, description=description, privacy=privacy))
    raise typer.Exit(code=code)


def _run_config(url: Optional[str]) -> int:
    if url is None:
        try:
            existing = load_server_url()
        except ConfigProblem:
            existing = None
        while True:
            entered = typer.prompt(
                "Server URL", default=existing or "", show_default=bool(existing)
            )
            try:
                url = normalize_server_url(entered)
                break
            except ConfigProblem as exc:
                typer.echo(str(exc), err=True)
    saved = save_server_url(url)
    typer.echo(f"Saved server URL: {saved}")
    typer.echo(f"Configuration file: {display_config_path()}")
    typer.echo("The upload secret is never saved; you will be prompted for it.")
    return 0


@app.command("config")
def config_command(
    url: Optional[str] = typer.Argument(None, help="Server URL (prompted if omitted)"),
) -> None:
    """Set the server URL. Only the URL is stored."""
    code = _handle(lambda: _run_config(url))
    raise typer.Exit(code=code)


def _run_status() -> int:
    url = _require_server_url()
    engine = UploadEngine(url, get_upload_secret())
    try:
        try:
            engine.check_auth()
        except AuthError as exc:
            raise CliProblem(str(exc)) from None
        jobs = engine.list_uploads(20)
    finally:
        engine.close()
    if not jobs:
        typer.echo("No uploads.")
        return 0
    for job in jobs:
        _print_status_lines(job)
    return 0


@app.command("status")
def status_command() -> None:
    """Show recent uploads and their server-side progress."""
    raise typer.Exit(code=_handle(_run_status))


def _run_retry(upload_id: str) -> int:
    url = _require_server_url()
    engine = UploadEngine(url, get_upload_secret())
    try:
        try:
            engine.check_auth()
        except AuthError as exc:
            raise CliProblem(str(exc)) from None
        job = engine.retry_upload(upload_id)
    finally:
        engine.close()
    typer.echo(f"Retry scheduled for {upload_id}: {job.get('status')}")
    _print_status_lines(job)
    return 0


@app.command("retry")
def retry_command(upload_id: str = typer.Argument(..., help="Upload ID")) -> None:
    """Resume an upload that is waiting for action or a retry."""
    raise typer.Exit(code=_handle(lambda: _run_retry(upload_id)))


def _run_cancel(upload_id: str) -> int:
    url = _require_server_url()
    engine = UploadEngine(url, get_upload_secret())
    try:
        try:
            engine.check_auth()
        except AuthError as exc:
            raise CliProblem(str(exc)) from None
        job = engine.cancel_upload(upload_id)
    finally:
        engine.close()
    typer.echo(f"Cancelled upload {upload_id}; the server copy was removed.")
    _print_status_lines(job)
    return 0


@app.command("cancel")
def cancel_command(upload_id: str = typer.Argument(..., help="Upload ID")) -> None:
    """Cancel an upload and remove its server copy."""
    raise typer.Exit(code=_handle(lambda: _run_cancel(upload_id)))


def _handle(action: Callable[[], int]) -> int:
    try:
        return action()
    except MetadataConflict as exc:
        typer.echo(f"Conflict: {exc}", err=True)
        existing = exc.existing
        if existing:
            typer.echo("Existing upload:", err=True)
            _print_status_lines(existing)
        return 1
    except UploadRejected as exc:
        typer.echo(f"Upload failed: {exc}", err=True)
        return 1
    except AuthError as exc:
        typer.echo(str(exc), err=True)
        return 1
    except RateLimited as exc:
        typer.echo(str(exc), err=True)
        return 1
    except EngineError as exc:
        typer.echo(f"Error: {exc}", err=True)
        return 1
    except CliProblem as exc:
        typer.echo(str(exc), err=True)
        return 1
    except ConfigProblem as exc:
        typer.echo(f"Configuration error: {exc}", err=True)
        return 1
    except (typer.Abort, KeyboardInterrupt):
        typer.echo("\nCancelled.", err=True)
        return 130


@app.callback(invoke_without_command=True)
def _root(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        typer.echo(ctx.get_help())
        raise typer.Exit(code=0)


def main(argv: Optional[list[str]] = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    if args:
        first = args[0]
        if not first.startswith("-") and first not in KNOWN_COMMANDS:
            args.insert(0, "upload")
    app(args=args, prog_name="yt-up", standalone_mode=True)
