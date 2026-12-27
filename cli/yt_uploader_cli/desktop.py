from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

DESKTOP_FILENAME = "upload-vid.desktop"


def desktop_exec_path(executable: Path) -> str:
    text = str(executable)
    special = set(' \t\n"\'\\><~|&;$*?#()`')
    if any(ch in special for ch in text):
        escaped = (
            text.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("`", "\\`")
            .replace("$", "\\$")
        )
        return f'"{escaped}"'
    return text


def desktop_entry(executable: Path) -> str:
    absolute = Path(executable).expanduser().absolute()
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Version=1.0\n"
        "Name=Upload Video\n"
        "Comment=Upload the clipboard video to YouTube via yt-uploader\n"
        f"Exec={desktop_exec_path(absolute)}\n"
        "Icon=video-x-generic\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Network;\n"
        "StartupNotify=false\n"
    )


def default_applications_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME")
    if base:
        return Path(base).expanduser() / "applications"
    return Path.home() / ".local" / "share" / "applications"


def default_executable() -> Path:
    found = shutil.which("upload-vid")
    if found:
        return Path(found).expanduser().absolute()
    return Path(sys.argv[0]).expanduser().absolute()


def install_desktop(
    executable: Path | None = None,
    applications_dir: Path | None = None,
) -> Path:
    target_executable = Path(executable or default_executable()).expanduser().absolute()
    directory = Path(applications_dir or default_applications_dir()).expanduser()
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / DESKTOP_FILENAME
    temporary = directory / f".{DESKTOP_FILENAME}.tmp"
    temporary.write_text(desktop_entry(target_executable), encoding="utf-8")
    os.chmod(temporary, 0o644)
    os.replace(temporary, target)
    return target
