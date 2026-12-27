from __future__ import annotations

import hmac
import math
import re
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from typing import Any, Iterator, Mapping

from .config import CHUNK_SIZE, Config
from .db import Database
from .errors import (
    ConflictError,
    DiskSpaceError,
    NotFoundError,
    OffsetConflict,
    StorageFailure,
    ValidationError,
)
from .storage import Storage, StorageError

SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PRIVACY_VALUES = {"private", "unlisted"}
TITLE_MAX = 100
DESCRIPTION_MAX = 5000
FILENAME_MAX = 255


def validate_create(payload: Mapping[str, Any], max_size_bytes: int) -> dict[str, Any]:
    def text(name: str) -> str:
        value = payload.get(name)
        if not isinstance(value, str):
            raise ValidationError(f"{name} must be a string")
        return value

    filename = text("filename")
    if not filename or len(filename) > FILENAME_MAX or "\x00" in filename:
        raise ValidationError(f"filename must be between 1 and {FILENAME_MAX} characters")
    title = text("title")
    if not title.strip() or len(title) > TITLE_MAX:
        raise ValidationError(f"title must be between 1 and {TITLE_MAX} characters")
    if "<" in title or ">" in title:
        raise ValidationError("title must not contain < or >")
    description = text("description")
    if len(description) > DESCRIPTION_MAX:
        raise ValidationError(f"description must be at most {DESCRIPTION_MAX} characters")
    privacy = text("privacy")
    if privacy not in PRIVACY_VALUES:
        raise ValidationError("privacy must be private or unlisted")
    sha256 = text("sha256")
    if not SHA256_RE.fullmatch(sha256):
        raise ValidationError("sha256 must be 64 hexadecimal characters")
    size = payload.get("size")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise ValidationError("size must be a positive integer")
    if size > max_size_bytes:
        raise ValidationError(
            f"file is larger than the configured maximum of {max_size_bytes} bytes"
        )
    return {
        "filename": filename,
        "size": size,
        "sha256": sha256.lower(),
        "title": title,
        "description": description,
        "privacy": privacy,
    }


def job_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "filename": row["filename"],
        "size": int(row["size"]),
        "sha256": row["sha256"],
        "title": row["title"],
        "description": row["description"],
        "privacy": row["privacy"],
        "status": row["status"],
        "offset": int(row["offset"]),
        "youtube_url": row["youtube_url"],
        "error": row["error"],
        "action_required": bool(row["needs_action"]),
        "next_attempt_at": row["next_attempt_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def enqueue_notification(
    conn: sqlite3.Connection,
    job_id: str,
    kind: str,
    text: str,
    now: float,
) -> None:
    conn.execute(
        "INSERT INTO notifications(job_id, kind, text, created_at, next_attempt_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (job_id, kind, text, now, now),
    )


class JobLocks:
    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}

    def for_job(self, upload_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(upload_id)
            if lock is None:
                lock = threading.Lock()
                self._locks[upload_id] = lock
            return lock


class UploadService:
    def __init__(self, config: Config, db: Database, storage: Storage, clock):
        self.config = config
        self.db = db
        self.storage = storage
        self.clock = clock
        self.locks = JobLocks()

    @contextmanager
    def lock_job(self, upload_id: str) -> Iterator[None]:
        with self.locks.for_job(upload_id):
            yield

    # ------------------------------------------------------------------ API
    def create_upload(self, payload: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
        data = validate_create(payload, self.config.max_size_bytes)
        now = self.clock.now()
        with self.db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM jobs WHERE sha256 = ? AND status != 'cancelled'",
                (data["sha256"],),
            ).fetchone()
            if existing is not None:
                same = all(
                    existing[key] == data[key]
                    for key in ("title", "description", "privacy", "size")
                )
                if not same:
                    raise ConflictError(
                        "An upload with this SHA-256 already exists with different metadata",
                        existing=job_to_dict(existing),
                    )
                return job_to_dict(existing), False

            reserved_row = conn.execute(
                "SELECT COALESCE(SUM(size - offset), 0) AS reserved FROM jobs "
                "WHERE status = 'receiving' AND stage = 'receive' AND offset < size"
            ).fetchone()
            reserved = int(reserved_row["reserved"])
            free = self.storage.free_bytes()
            if free < data["size"] + reserved + self.config.min_free_bytes:
                raise DiskSpaceError(
                    "Not enough free disk space on the server for this upload"
                )

            upload_id = str(uuid.uuid4())
            conn.execute(
                "INSERT INTO jobs(id, sha256, filename, size, title, description, "
                "privacy, status, stage, offset, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'receiving', 'receive', 0, ?, ?)",
                (
                    upload_id,
                    data["sha256"],
                    data["filename"],
                    data["size"],
                    data["title"],
                    data["description"],
                    data["privacy"],
                    now,
                    now,
                ),
            )
            enqueue_notification(
                conn,
                upload_id,
                "update",
                f"Received: {data['title']} ({data['size']} bytes). "
                "Waiting for the complete file and SHA-256 verification.",
                now,
            )
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
        assert row is not None
        return job_to_dict(row), True

    def get_upload(self, upload_id: str) -> dict[str, Any] | None:
        row = self.db.one("SELECT * FROM jobs WHERE id = ?", (upload_id,))
        return job_to_dict(row) if row is not None else None

    def list_uploads(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.db.query(
            "SELECT * FROM jobs WHERE status != 'cancelled' "
            "ORDER BY updated_at DESC, created_at DESC LIMIT ?",
            (limit,),
        )
        return [job_to_dict(row) for row in rows]

    def commit_chunk(
        self,
        upload_id: str,
        expected_offset: int,
        temp_path,
        length: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        if now is None:
            now = self.clock.now()
        with self.lock_job(upload_id):
            try:
                with self.db.transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                    ).fetchone()
                    if row is None:
                        raise NotFoundError("Upload not found")
                    if row["status"] != "receiving" or row["stage"] != "receive":
                        raise OffsetConflict(int(row["offset"]), row["status"])
                    if int(row["offset"]) != expected_offset:
                        raise OffsetConflict(int(row["offset"]), row["status"])
                    if length <= 0:
                        raise ValidationError("Chunk must not be empty")
                    if length > CHUNK_SIZE:
                        raise ValidationError("Chunk is larger than 8 MiB")
                    if expected_offset + length > int(row["size"]):
                        raise ValidationError("Chunk extends past the end of the upload")
                    try:
                        new_offset = self.storage.commit_chunk(
                            temp_path, upload_id, expected_offset
                        )
                    except StorageError as exc:
                        raise StorageFailure(str(exc)) from exc
                    if new_offset != expected_offset + length:
                        raise StorageFailure("Chunk size changed while it was being stored")
                    final = new_offset == int(row["size"])
                    stage = "hash" if final else "receive"
                    next_attempt = now if final else None
                    conn.execute(
                        "UPDATE jobs SET offset = ?, stage = ?, next_attempt_at = ?, "
                        "error = NULL, updated_at = ? WHERE id = ?",
                        (new_offset, stage, next_attempt, now, upload_id),
                    )
                    updated = conn.execute(
                        "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                    ).fetchone()
            except StorageFailure:
                raise
            assert updated is not None
            return job_to_dict(updated)

    def cancel_upload(self, upload_id: str) -> dict[str, Any]:
        now = self.clock.now()
        with self.lock_job(upload_id):
            try:
                with self.db.transaction() as conn:
                    row = conn.execute(
                        "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                    ).fetchone()
                    if row is None:
                        raise NotFoundError("Upload not found")
                    if row["status"] == "done":
                        raise ConflictError("Completed uploads cannot be cancelled")
                    if row["status"] == "cancelled":
                        return job_to_dict(row)
                    # The file is removed before the state change. A failure here
                    # leaves the job unchanged so the caller can retry.
                    self.storage.delete_video(upload_id)
                    conn.execute(
                        "UPDATE jobs SET status = 'cancelled', stage = 'none', "
                        "needs_action = 0, action_kind = NULL, next_attempt_at = NULL, "
                        "youtube_session = NULL, error = 'Cancelled by user', "
                        "updated_at = ? WHERE id = ?",
                        (now, upload_id),
                    )
                    conn.execute(
                        "DELETE FROM notifications WHERE job_id = ? AND sent_at IS NULL",
                        (upload_id,),
                    )
                    updated = conn.execute(
                        "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                    ).fetchone()
            except StorageError as exc:
                raise StorageFailure(str(exc)) from exc
            assert updated is not None
            return job_to_dict(updated)

    def retry_upload(self, upload_id: str) -> dict[str, Any]:
        now = self.clock.now()
        with self.lock_job(upload_id):
            with self.db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                ).fetchone()
                if row is None:
                    raise NotFoundError("Upload not found")
                if row["status"] not in {"retry_wait"}:
                    raise ConflictError("Only uploads waiting for a retry can be retried")
                clear_session = row["stage"] == "upload" and row["action_kind"] == "session_expired"
                conn.execute(
                    "UPDATE jobs SET status = 'retry_wait', needs_action = 0, "
                    "action_kind = NULL, next_attempt_at = ?, error = NULL, "
                    + ("youtube_session = NULL, youtube_offset = 0, upload_synced = 0, " if clear_session else "")
                    + "updated_at = ? WHERE id = ?",
                    (now, now, upload_id),
                )
                updated = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                ).fetchone()
            assert updated is not None
            return job_to_dict(updated)

    # ------------------------------------------------------- authentication
    def authenticate(self, header: str | None, ip: str) -> tuple[str, int]:
        """Return (ok|invalid|blocked, retry_after_seconds)."""
        now = self.clock.now()
        with self.db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM auth_failures WHERE ip = ?", (ip,)
            ).fetchone()
            if row is not None and row["blocked_until"] is not None:
                if float(row["blocked_until"]) > now:
                    return "blocked", max(1, math.ceil(float(row["blocked_until"]) - now))
                # The block has elapsed. Give this attempt a fresh window.
                conn.execute("DELETE FROM auth_failures WHERE ip = ?", (ip,))
                row = None

            header = header or ""
            provided = ""
            if header[:7].lower() == "bearer " and len(header) <= 600:
                provided = header[7:]
            valid = hmac.compare_digest(
                provided.encode("utf-8"), self.config.upload_secret.encode("utf-8")
            )
            if valid:
                if row is not None:
                    conn.execute("DELETE FROM auth_failures WHERE ip = ?", (ip,))
                return "ok", 0

            failures = 1
            window_start = now
            if row is not None and now - float(row["window_start"]) < self.config.auth_window_seconds:
                failures = int(row["failures"]) + 1
                window_start = float(row["window_start"])
            blocked_until = None
            if failures >= self.config.auth_max_failures:
                blocked_until = now + self.config.auth_block_seconds
            conn.execute(
                "INSERT INTO auth_failures(ip, failures, window_start, blocked_until) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(ip) DO UPDATE SET "
                "failures = excluded.failures, window_start = excluded.window_start, "
                "blocked_until = excluded.blocked_until",
                (ip, failures, window_start, blocked_until),
            )
            return "invalid", 0

    # --------------------------------------------------------- restart state
    def startup_recover(self, now: float) -> None:
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET upload_synced = 0 "
                "WHERE stage = 'upload' AND youtube_session IS NOT NULL"
            )
            conn.execute(
                "UPDATE jobs SET next_attempt_at = ? WHERE status = 'uploading'",
                (now,),
            )
            # Replacing credentials requires recreating the container. Resume
            # authorization failures once on startup; other action-required
            # failures (such as a rejected video) still need an explicit retry.
            conn.execute(
                "UPDATE jobs SET needs_action = 0, action_kind = NULL, "
                "status = 'retry_wait', next_attempt_at = ?, error = NULL, updated_at = ? "
                "WHERE needs_action = 1 AND action_kind = 'auth'",
                (now, now),
            )
