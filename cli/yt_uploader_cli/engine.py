"""Shared upload engine used by both the yt-up CLI and the rofi front end."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

CHUNK_SIZE = 8 * 1024 * 1024
TITLE_MAX = 100
DESCRIPTION_MAX = 5000
PRIVACY_VALUES = ("private", "unlisted")
FILENAME_MAX = 255

ProgressCallback = Callable[[str, int, int], None]


class EngineError(Exception):
    """Base class for user-facing failures from the upload engine."""


class AuthError(EngineError):
    pass


class RateLimited(EngineError):
    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class MetadataConflict(EngineError):
    def __init__(self, message: str, existing: dict[str, Any] | None = None):
        super().__init__(message)
        self.existing = existing


class UploadRejected(EngineError):
    pass


def validate_title(value: str) -> str:
    if not value.strip():
        raise ValueError("Name is required")
    if len(value) > TITLE_MAX:
        raise ValueError(f"Name must be at most {TITLE_MAX} characters")
    if "<" in value or ">" in value:
        raise ValueError("Name must not contain < or >")
    return value


def validate_description(value: str) -> str:
    if len(value) > DESCRIPTION_MAX:
        raise ValueError(f"Description must be at most {DESCRIPTION_MAX} characters")
    return value


def validate_privacy(value: str) -> str:
    if value not in PRIVACY_VALUES:
        raise ValueError("Privacy must be either private or unlisted")
    return value


def hash_file(path: Path, on_progress: ProgressCallback | None = None) -> tuple[str, int]:
    digest = hashlib.sha256()
    total = 0
    with path.open("rb") as handle:
        while True:
            block = handle.read(1024 * 1024)
            if not block:
                break
            digest.update(block)
            total += len(block)
            if on_progress is not None:
                on_progress("hashing", total, path.stat().st_size)
    return digest.hexdigest(), total


def _detail_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return f"Server returned HTTP {response.status_code}"
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, str):
        return detail
    if isinstance(detail, dict):
        message = detail.get("message")
        if isinstance(message, str):
            return message
    if isinstance(detail, list) and detail:
        first = detail[0]
        if isinstance(first, dict) and isinstance(first.get("msg"), str):
            return str(first["msg"])
    return f"Server returned HTTP {response.status_code}"


class UploadEngine:
    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        poll_interval: float = 0.2,
        max_retries: int = 8,
        max_resets: int = 2,
        timeout: float = 30.0,
    ):
        self.base_url = base_url.rstrip("/")
        self._secret = secret
        self._owns_client = client is None
        if client is None:
            self._client = httpx.Client(
                base_url=self.base_url,
                timeout=httpx.Timeout(timeout, read=120.0, write=120.0),
                follow_redirects=False,
                headers={"Authorization": f"Bearer {secret}"},
            )
        else:
            self._client = client
            self._client.headers["Authorization"] = f"Bearer {secret}"
        self._sleep = sleep
        self._poll_interval = poll_interval
        self._max_retries = max_retries
        self._max_resets = max_resets

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "UploadEngine":
        return self

    def __exit__(self, *exc_info) -> None:
        self.close()

    def __repr__(self) -> str:
        return f"UploadEngine(base_url={self.base_url!r})"

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    # ------------------------------------------------------------- transport
    def _raise_for_response(self, response: httpx.Response, *, allow: tuple[int, ...] = ()) -> None:
        if response.status_code < 400 or response.status_code in allow:
            return
        if response.status_code == 401:
            raise AuthError("The server rejected the upload secret")
        if response.status_code == 429:
            retry_after = None
            header = response.headers.get("retry-after")
            if header:
                try:
                    retry_after = int(header)
                except ValueError:
                    retry_after = None
            message = "Too many failed authentication attempts; the server temporarily blocked this device"
            if retry_after:
                message += f" (try again in {retry_after} seconds)"
            raise RateLimited(message, retry_after)
        if response.status_code == 409 and not allow:
            detail = None
            try:
                detail = response.json().get("detail")
            except (ValueError, AttributeError):
                pass
            if isinstance(detail, dict) and "existing" in detail:
                raise MetadataConflict(
                    str(detail.get("message", "Upload conflict")),
                    detail.get("existing") if isinstance(detail.get("existing"), dict) else None,
                )
        raise EngineError(_detail_message(response))

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return self._client.request(method, self._url(path), **kwargs)
        except httpx.HTTPError as exc:
            raise EngineError(
                f"Could not reach the server at {self.base_url} ({type(exc).__name__})"
            ) from None

    def check_auth(self) -> None:
        response = self._request("GET", "/auth/check")
        self._raise_for_response(response, allow=(204, 200))

    def get_upload(self, upload_id: str) -> dict[str, Any]:
        response = self._request("GET", f"/uploads/{upload_id}")
        self._raise_for_response(response)
        payload = response.json()
        if not isinstance(payload, dict):
            raise EngineError("Server returned an unexpected upload status")
        return payload

    def list_uploads(self, limit: int = 20) -> list[dict[str, Any]]:
        response = self._request("GET", "/uploads", params={"limit": limit})
        self._raise_for_response(response)
        payload = response.json()
        if not isinstance(payload, list):
            raise EngineError("Server returned an unexpected upload list")
        return payload

    def retry_upload(self, upload_id: str) -> dict[str, Any]:
        response = self._request("POST", f"/uploads/{upload_id}/retry")
        self._raise_for_response(response)
        return response.json()

    def cancel_upload(self, upload_id: str) -> dict[str, Any]:
        response = self._request("POST", f"/uploads/{upload_id}/cancel")
        self._raise_for_response(response)
        return response.json()

    # ---------------------------------------------------------------- upload
    def upload(
        self,
        path: Path | str,
        *,
        title: str,
        description: str = "",
        privacy: str,
        on_progress: ProgressCallback | None = None,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        validate_title(title)
        validate_description(description)
        validate_privacy(privacy)
        file_path = Path(path)
        try:
            stat = file_path.stat()
        except OSError as exc:
            raise EngineError(f"Cannot read {file_path}: {exc.strerror or exc}") from None
        if not file_path.is_file():
            raise EngineError(f"{file_path} is not a regular file")
        if stat.st_size <= 0:
            raise EngineError(f"{file_path} is empty")
        filename = file_path.name
        if len(filename) > FILENAME_MAX:
            raise EngineError("The file name is too long")

        # Never send any file data until the server has accepted the secret.
        self.check_auth()
        digest, size = hash_file(file_path, on_progress)
        if size != stat.st_size:
            raise EngineError("The file changed while it was being read")

        created = self._create_job(
            filename=filename,
            size=size,
            sha256=digest,
            title=title,
            description=description,
            privacy=privacy,
        )
        upload_id = str(created["id"])
        resets = 0
        chunks_retry = 0
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise EngineError("Upload cancelled")
            job = self.get_upload(upload_id)
            status = job.get("status")
            offset = int(job.get("offset") or 0)
            if status == "receiving" and job.get("error") and offset == 0:
                # The server discarded the received bytes (for example after a
                # hash mismatch) and is waiting for a fresh copy from byte zero.
                resets += 1
                if resets > self._max_resets:
                    raise UploadRejected(
                        "The server rejected the file after receiving it: "
                        f"{job['error']}"
                    )
            if status == "receiving" and offset < size:
                offset = self._send_from(
                    file_path, upload_id, offset, size, on_progress, cancel_event
                )
                continue
            if status == "receiving":
                if job.get("error"):
                    resets += 1
                    if resets > self._max_resets:
                        raise UploadRejected(
                            "The server rejected the file after receiving it: "
                            f"{job['error']}"
                        )
                    self._sleep(self._poll_interval)
                    continue
                if on_progress is not None:
                    on_progress("verifying", size, size)
                self._sleep(self._poll_interval)
                continue
            if status == "cancelled":
                raise UploadRejected("The upload was cancelled")
            # The server has verified the complete file and queued it.
            return job

    def _create_job(
        self,
        *,
        filename: str,
        size: int,
        sha256: str,
        title: str,
        description: str,
        privacy: str,
    ) -> dict[str, Any]:
        payload = {
            "filename": filename,
            "size": size,
            "sha256": sha256,
            "title": title,
            "description": description,
            "privacy": privacy,
        }
        response = self._request("POST", "/uploads", json=payload)
        self._raise_for_response(response, allow=(201, 200))
        body = response.json()
        if not isinstance(body, dict) or "id" not in body:
            raise EngineError("Server returned an unexpected create response")
        return body

    def _send_from(
        self,
        path: Path,
        upload_id: str,
        start_offset: int,
        size: int,
        on_progress: ProgressCallback | None,
        cancel_event: threading.Event | None,
    ) -> int:
        offset = start_offset
        if on_progress is not None:
            on_progress("uploading", offset, size)
        with path.open("rb") as handle:
            handle.seek(offset)
            while offset < size:
                if cancel_event is not None and cancel_event.is_set():
                    raise EngineError("Upload cancelled")
                piece = handle.read(min(CHUNK_SIZE, size - offset))
                if not piece:
                    raise EngineError("The file changed while it was being sent")
                response = self._send_chunk(upload_id, offset, piece)
                if response is None:
                    continue
                if response.status_code == 409:
                    # Our offset was stale (for example after a lost response).
                    job = self.get_upload(upload_id)
                    if job.get("status") == "receiving" and job.get("offset") is not None:
                        new_offset = int(job["offset"])
                        if new_offset == offset:
                            # Another writer is active or the server is mid-reset.
                            self._sleep(self._retry_delay(1))
                            continue
                        if new_offset < size:
                            return new_offset
                        return size
                    return int(job.get("offset") or 0)
                offset += len(piece)
                handle.seek(offset)
                if on_progress is not None:
                    on_progress("uploading", offset, size)
        return offset

    def _retry_delay(self, attempt: int) -> float:
        return min(10.0, 0.25 * (2 ** min(attempt - 1, 5)))

    def _send_chunk(self, upload_id: str, offset: int, piece: bytes) -> httpx.Response | None:
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.patch(
                    self._url(f"/uploads/{upload_id}"),
                    params={"offset": offset},
                    content=piece,
                    headers={"Content-Type": "application/octet-stream"},
                )
            except httpx.HTTPError:
                if attempt >= self._max_retries:
                    raise EngineError(
                        "Lost connection to the server while sending the file; run the command again to resume"
                    ) from None
                self._sleep(self._retry_delay(attempt))
                continue
            if response.status_code in (200, 409, 507, 413, 422, 404, 400):
                if response.status_code == 200:
                    return response
                if response.status_code == 409:
                    return response
                self._raise_for_response(response)
            if response.status_code == 401:
                self._raise_for_response(response)
            if response.status_code == 429:
                self._raise_for_response(response)
            if response.status_code in (500, 502, 503, 504):
                if attempt >= self._max_retries:
                    raise EngineError(
                        "The server repeatedly failed to store the file; run the command again to resume"
                    )
                self._sleep(self._retry_delay(attempt))
                continue
            self._raise_for_response(response)
