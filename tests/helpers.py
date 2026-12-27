from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from fastapi.testclient import TestClient

from yt_uploader_server.app import create_app
from yt_uploader_server.config import CHUNK_SIZE, Config

SECRET = "test-secret-0123456789"


def make_config(data_dir: Path, **overrides) -> Config:
    env = {
        "DATA_DIR": str(data_dir),
        "UPLOAD_SECRET": SECRET,
        "FAKE_SERVICES": "true",
        "MIN_FREE_GB": "0",
    }
    env.update({key: str(value) for key, value in overrides.items()})
    return Config.from_env(env)


class ApiHarness:
    def __init__(self, data_dir: Path, **overrides):
        self.data_dir = data_dir
        self.config = make_config(data_dir, **overrides)
        self.client: TestClient | None = None

    def __enter__(self) -> "ApiHarness":
        self.client = TestClient(create_app(self.config))
        self.client.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        assert self.client is not None
        self.client.__exit__(exc_type, exc, tb)
        self.client = None

    @property
    def c(self) -> TestClient:
        assert self.client is not None
        return self.client

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.config.upload_secret}"}

    def get(self, path: str, **kwargs):
        return self.c.get(path, headers=self.headers, **kwargs)

    def post(self, path: str, **kwargs):
        headers = {**self.headers, **kwargs.pop("headers", {})}
        return self.c.post(path, headers=headers, **kwargs)

    def patch(self, path: str, **kwargs):
        headers = {**self.headers, **kwargs.pop("headers", {})}
        return self.c.patch(path, headers=headers, **kwargs)

    def create(self, data: bytes, *, title="Test video", description="A description", privacy="unlisted", filename="clip.mp4", sha256=None):
        import hashlib

        return self.post(
            "/uploads",
            json={
                "filename": filename,
                "size": len(data),
                "sha256": sha256 or hashlib.sha256(data).hexdigest(),
                "title": title,
                "description": description,
                "privacy": privacy,
            },
        )

    def upload_chunks(self, upload_id: str, data: bytes, offset: int = 0):
        position = offset
        last = None
        while position < len(data):
            piece = data[position : position + CHUNK_SIZE]
            last = self.patch(
                f"/uploads/{upload_id}?offset={position}",
                content=piece,
                headers={**self.headers, "Content-Type": "application/octet-stream"},
            )
            if last.status_code != 200:
                return last
            position += len(piece)
        return last

    def job(self, upload_id: str) -> dict:
        response = self.get(f"/uploads/{upload_id}")
        assert response.status_code == 200, response.text
        return response.json()

    def fake_state(self) -> dict:
        response = self.get("/fake/state")
        assert response.status_code == 200, response.text
        return response.json()

    def configure_fake(self, **controls) -> None:
        response = self.post("/fake/config", json=controls)
        assert response.status_code == 200, response.text

    def advance(self, seconds: float) -> float:
        response = self.post("/fake/advance", json={"seconds": seconds})
        assert response.status_code == 200, response.text
        return float(response.json()["now"])

    def advance_without_auth(self, seconds: float) -> float:
        """For tests where this client's IP is intentionally auth-blocked."""
        control = self.c.app.state.fake_control
        worker = self.c.app.state.worker
        now = control.advance(seconds)
        worker.wake()
        return now

    def wait_until(
        self,
        predicate: Callable[[], object],
        *,
        timeout: float = 5.0,
        message: str = "condition was not met",
    ):
        import time

        deadline = time.monotonic() + timeout
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            try:
                value = predicate()
                if value:
                    return value
            except AssertionError as exc:
                last_exc = exc
            time.sleep(0.01)
        if last_exc is not None:
            raise AssertionError(f"{message}: {last_exc}") from last_exc
        raise AssertionError(message)

    def wait_job(self, upload_id: str, *statuses: str, timeout: float = 5.0) -> dict:
        return self.wait_until(
            lambda: (lambda job: job if job["status"] in statuses else None)(
                self.job(upload_id)
            ),
            timeout=timeout,
            message=f"job {upload_id} did not reach {statuses}; last={self.job(upload_id)}",
        )

    def submit(
        self,
        data: bytes,
        *,
        title: str = "Test video",
        description: str = "A description",
        privacy: str = "unlisted",
    ) -> str:
        response = self.create(data, title=title, description=description, privacy=privacy)
        assert response.status_code in (200, 201), response.text
        upload_id = response.json()["id"]
        last = self.upload_chunks(upload_id, data)
        if last is not None:
            assert last.status_code == 200, last.text
        return upload_id
