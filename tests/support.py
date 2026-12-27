from __future__ import annotations

import socket
import threading
import time
from pathlib import Path

import httpx
import uvicorn

from yt_uploader_server.app import create_app
from tests.helpers import make_config


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class LiveServer:
    """Run the real FastAPI app under uvicorn on a loopback port."""

    def __init__(self, data_dir: Path, **overrides):
        self.data_dir = data_dir
        self.port = free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.config = make_config(
            data_dir,
            LISTEN_HOST="127.0.0.1",
            LISTEN_PORT=self.port,
            PORT=self.port,
            **overrides,
        )
        self._app = create_app(self.config)
        self._server = uvicorn.Server(
            uvicorn.Config(
                self._app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                access_log=False,
                lifespan="on",
            )
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    @property
    def secret(self) -> str:
        return self.config.upload_secret

    def __enter__(self) -> "LiveServer":
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._server.started:
                return self
            if not self._thread.is_alive():
                break
            time.sleep(0.01)
        raise RuntimeError("Live server did not start")

    def __exit__(self, *exc_info) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.secret}"}

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=self.base_url, headers=self.headers, timeout=10)

    def wait_until(self, predicate, *, timeout: float = 5.0, message: str = "timeout"):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value:
                    return value
            except Exception as exc:  # noqa: BLE001 - poll helper
                last_error = exc
            time.sleep(0.01)
        if last_error is not None:
            raise AssertionError(f"{message}: {last_error}") from last_error
        raise AssertionError(message)
