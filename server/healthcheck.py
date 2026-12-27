"""Authenticated container health check. The secret stays in this process's memory."""

from __future__ import annotations

import os
import sys
import urllib.error
import urllib.request

PORT = os.environ.get("PORT", "8765")


def main() -> int:
    secret = os.environ.get("UPLOAD_SECRET")
    if not secret:
        return 1
    request = urllib.request.Request(
        f"http://127.0.0.1:{PORT}/healthz",
        headers={"Authorization": f"Bearer {secret}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return 0 if response.status == 200 else 1
    except (urllib.error.URLError, OSError, ValueError):
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
