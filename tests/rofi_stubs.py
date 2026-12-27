from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def _script(body: str) -> str:
    return f"#!{sys.executable}\n" + body


COMMON = """
import json, os, sys
def log(tool):
    path = os.environ.get("STUB_LOG")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"tool": tool, "args": sys.argv[1:]}) + "\\n")
"""

WL_PASTE = COMMON + """
log("wl-paste")
args = sys.argv[1:]
if "--list-types" in args:
    sys.stdout.write(os.environ.get("STUB_WL_TYPES", "text/plain"))
    sys.exit(int(os.environ.get("STUB_WL_TYPES_CODE", "0")))
sys.stdout.write(os.environ.get("STUB_WL_CONTENT", ""))
sys.exit(int(os.environ.get("STUB_WL_CONTENT_CODE", "0")))
"""

FFPROBE = COMMON + """
log("ffprobe")
sys.stdout.write(os.environ.get("STUB_FFPROBE_OUT", "video\\n"))
sys.stderr.write(os.environ.get("STUB_FFPROBE_ERR", ""))
sys.exit(int(os.environ.get("STUB_FFPROBE_CODE", "0")))
"""

ROFI = COMMON + """
log("rofi")
queue_path = os.environ["STUB_ROFI_FILE"]
state_path = os.environ["STUB_ROFI_STATE"]
with open(queue_path, encoding="utf-8") as handle:
    queue = json.load(handle)
try:
    with open(state_path, encoding="utf-8") as handle:
        index = int(handle.read() or "0")
except FileNotFoundError:
    index = 0
item = queue[index] if index < len(queue) else {"code": 1, "out": ""}
with open(state_path, "w", encoding="utf-8") as handle:
    handle.write(str(index + 1))
sys.stdout.write(item.get("out", ""))
sys.stderr.write(item.get("err", ""))
sys.exit(int(item.get("code", 0)))
"""

NOTIFY = COMMON + """
log("notify-send")
if os.environ.get("STUB_NOTIFY_FAIL") == "1":
    sys.exit(1)
args = sys.argv[1:]
if "--print-id" in args:
    sys.stdout.write(os.environ.get("STUB_NOTIFY_ID", "4242") + "\\n")
sys.exit(0)
"""


def install_stubs(bin_dir: Path) -> dict[str, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    scripts = {
        "wl-paste": WL_PASTE,
        "ffprobe": FFPROBE,
        "rofi": ROFI,
        "notify-send": NOTIFY,
    }
    paths = {}
    for name, body in scripts.items():
        path = bin_dir / name
        path.write_text(_script(body), encoding="utf-8")
        path.chmod(0o755)
        paths[name] = path
    return paths


def read_tool_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
