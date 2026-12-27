from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Mapping

from .db import Database
from .errors import UpstreamError

FAKE_CONTROL_DEFAULTS: dict[str, int] = {
    "drop_upload_chunks": 0,
    "quota_failures": 0,
    "revoked": 0,
    "process_polls": 0,
    "reject_videos": 0,
    "telegram_failures": 0,
    "session_expired": 0,
}


@dataclass(frozen=True)
class UploadState:
    offset: int
    video_id: str | None


@dataclass(frozen=True)
class VideoState:
    found: bool
    upload_status: str
    privacy_status: str | None
    failure_reason: str


class PersistentFakeClock:
    """A clock stored in SQLite so a server restart does not move time."""

    def __init__(self, db: Database, initial: float):
        self.db = db
        with db.transaction() as conn:
            row = conn.execute("SELECT now FROM fake_clock WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO fake_clock(id, now) VALUES (1, ?)", (initial,)
                )

    def now(self) -> float:
        row = self.db.one("SELECT now FROM fake_clock WHERE id = 1")
        assert row is not None
        return float(row["now"])

    def advance(self, seconds: float) -> float:
        if seconds < 0:
            raise ValueError("Cannot move the fake clock backwards")
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE fake_clock SET now = now + ? WHERE id = 1", (seconds,)
            )
            row = conn.execute("SELECT now FROM fake_clock WHERE id = 1").fetchone()
        assert row is not None
        return float(row["now"])


class FakeControl:
    def __init__(self, db: Database, clock: PersistentFakeClock):
        self.db = db
        self.clock = clock

    @staticmethod
    def _control(conn: sqlite3.Connection, key: str) -> int:
        row = conn.execute(
            "SELECT value FROM fake_control WHERE key = ?", (key,)
        ).fetchone()
        return int(json.loads(row["value"])) if row is not None else 0

    @staticmethod
    def _set_control(conn: sqlite3.Connection, key: str, value: int) -> None:
        conn.execute(
            "INSERT INTO fake_control(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(int(value))),
        )

    def set(self, values: Mapping[str, Any]) -> None:
        with self.db.transaction() as conn:
            for key, raw in values.items():
                if key not in FAKE_CONTROL_DEFAULTS:
                    raise ValueError(f"Unknown fake control: {key}")
                if isinstance(raw, bool):
                    value = int(raw)
                elif isinstance(raw, int) and raw >= 0:
                    value = raw
                else:
                    raise ValueError(f"Fake control {key} must be a non-negative integer")
                self._set_control(conn, key, value)

    def reset(self) -> None:
        with self.db.transaction() as conn:
            for table in (
                "fake_calls",
                "fake_upload_sessions",
                "fake_videos",
                "fake_telegram_messages",
                "fake_control",
            ):
                conn.execute(f"DELETE FROM {table}")

    def advance(self, seconds: float) -> float:
        return self.clock.advance(seconds)

    def state(self) -> dict[str, Any]:
        now = self.clock.now()
        controls: dict[str, int] = {}
        with self.db.transaction() as conn:
            for key in FAKE_CONTROL_DEFAULTS:
                controls[key] = self._control(conn, key)
            calls = [
                dict(row)
                for row in conn.execute(
                    "SELECT service, method, detail, at FROM fake_calls ORDER BY id"
                )
            ]
            sessions = [
                dict(row)
                for row in conn.execute(
                    "SELECT uri, total, received, video_id "
                    "FROM fake_upload_sessions ORDER BY uri"
                )
            ]
            videos = [
                dict(row)
                for row in conn.execute(
                    "SELECT id, title, description, privacy, polls_remaining "
                    "FROM fake_videos ORDER BY id"
                )
            ]
            messages = [
                {"text": row["text"], "at": row["at"]}
                for row in conn.execute(
                    "SELECT text, at FROM fake_telegram_messages ORDER BY id"
                )
            ]
        return {
            "fake": True,
            "now": now,
            "controls": controls,
            "calls": calls,
            "sessions": sessions,
            "videos": videos,
            "telegram_messages": messages,
        }


class FakeYouTube:
    def __init__(self, db: Database, clock: PersistentFakeClock):
        self.db = db
        self.clock = clock

    @staticmethod
    def _record(
        conn: sqlite3.Connection, method: str, detail: str, now: float
    ) -> None:
        conn.execute(
            "INSERT INTO fake_calls(service, method, detail, at) VALUES ('youtube', ?, ?, ?)",
            (method, detail, now),
        )

    @staticmethod
    def _control(conn: sqlite3.Connection, key: str) -> int:
        return FakeControl._control(conn, key)

    def create_session(self, job: Mapping[str, Any]) -> str:
        now = self.clock.now()
        failure: UpstreamError | None = None
        uri: str | None = None
        with self.db.transaction() as conn:
            self._record(conn, "videos.insert", f"size={job['size']}", now)
            if self._control(conn, "revoked"):
                failure = UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                )
            elif self._control(conn, "quota_failures") > 0:
                FakeControl._set_control(
                    conn, "quota_failures", self._control(conn, "quota_failures") - 1
                )
                failure = UpstreamError(
                    "quota", "YouTube daily quota is exhausted"
                )
            else:
                uri = f"fake-session://youtube/{uuid.uuid4()}"
                conn.execute(
                    "INSERT INTO fake_upload_sessions"
                    "(uri, total, received, title, description, privacy) "
                    "VALUES (?, ?, 0, ?, ?, ?)",
                    (
                        uri,
                        job["size"],
                        job["title"],
                        job["description"],
                        job["privacy"],
                    ),
                )
        if failure is not None:
            raise failure
        assert uri is not None
        return uri

    def query_upload(self, session_uri: str, total: int) -> UploadState:
        now = self.clock.now()
        failure: UpstreamError | None = None
        state: UploadState | None = None
        with self.db.transaction() as conn:
            self._record(conn, "upload.query", "", now)
            if self._control(conn, "revoked"):
                failure = UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                )
            elif self._control(conn, "session_expired"):
                failure = UpstreamError(
                    "session_expired",
                    "The YouTube upload session expired. Retry to start a new upload "
                    "after confirming no earlier upload exists.",
                )
            else:
                row = conn.execute(
                    "SELECT total, received, video_id, title, description, privacy "
                    "FROM fake_upload_sessions WHERE uri = ?",
                    (session_uri,),
                ).fetchone()
                if row is None or row["total"] != total:
                    failure = UpstreamError(
                        "session_expired",
                        "The YouTube upload session expired. Retry to start a new upload "
                        "after confirming no earlier upload exists.",
                    )
                elif row["video_id"] is not None:
                    state = UploadState(int(row["total"]), str(row["video_id"]))
                else:
                    state = UploadState(int(row["received"]), None)
        if failure is not None:
            raise failure
        assert state is not None
        return state

    def upload_chunk(
        self,
        session_uri: str,
        start: int,
        end: int,
        total: int,
        file_path: Any = None,
    ) -> UploadState:
        now = self.clock.now()
        failure: UpstreamError | None = None
        state: UploadState | None = None
        with self.db.transaction() as conn:
            self._record(conn, "upload.put", f"{start}-{end}/{total}", now)
            if self._control(conn, "revoked"):
                failure = UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                )
            elif self._control(conn, "session_expired"):
                failure = UpstreamError(
                    "session_expired",
                    "The YouTube upload session expired. Retry to start a new upload "
                    "after confirming no earlier upload exists.",
                )
            else:
                row = conn.execute(
                    "SELECT total, received, video_id, title, description, privacy "
                    "FROM fake_upload_sessions WHERE uri = ?",
                    (session_uri,),
                ).fetchone()
                if row is None or row["total"] != total:
                    failure = UpstreamError(
                        "session_expired",
                        "The YouTube upload session expired. Retry to start a new upload "
                        "after confirming no earlier upload exists.",
                    )
                else:
                    received = int(row["received"])
                    video_id = row["video_id"]
                    if video_id is not None:
                        state = UploadState(total, str(video_id))
                    elif start != received or end <= start or end > total:
                        state = UploadState(received, None)
                    else:
                        new_video_id = None
                        if end == total:
                            new_video_id = str(uuid.uuid4())
                            conn.execute(
                                "INSERT INTO fake_videos(id, title, description, privacy, polls_remaining) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (
                                    new_video_id,
                                    row["title"],
                                    row["description"],
                                    row["privacy"],
                                    self._control(conn, "process_polls"),
                                ),
                            )
                            conn.execute(
                                "UPDATE fake_upload_sessions SET video_id = ? WHERE uri = ?",
                                (new_video_id, session_uri),
                            )
                        conn.execute(
                            "UPDATE fake_upload_sessions SET received = ? WHERE uri = ?",
                            (end, session_uri),
                        )
                        state = UploadState(end, new_video_id)
                        if self._control(conn, "drop_upload_chunks") > 0:
                            FakeControl._set_control(
                                conn,
                                "drop_upload_chunks",
                                self._control(conn, "drop_upload_chunks") - 1,
                            )
                            failure = UpstreamError(
                                "transient",
                                "Connection to YouTube was interrupted while sending data",
                            )
        if failure is not None:
            raise failure
        assert state is not None
        return state

    def get_video(self, video_id: str) -> VideoState:
        now = self.clock.now()
        failure: UpstreamError | None = None
        state: VideoState | None = None
        with self.db.transaction() as conn:
            self._record(conn, "videos.list", video_id, now)
            if self._control(conn, "revoked"):
                failure = UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                )
            else:
                row = conn.execute(
                    "SELECT privacy, polls_remaining FROM fake_videos WHERE id = ?",
                    (video_id,),
                ).fetchone()
                if row is None:
                    state = VideoState(False, "missing", None, "")
                elif self._control(conn, "reject_videos"):
                    state = VideoState(
                        True, "rejected", row["privacy"], "rejected by policy"
                    )
                elif int(row["polls_remaining"]) > 0:
                    conn.execute(
                        "UPDATE fake_videos SET polls_remaining = polls_remaining - 1 WHERE id = ?",
                        (video_id,),
                    )
                    state = VideoState(True, "uploaded", row["privacy"], "")
                else:
                    state = VideoState(True, "processed", row["privacy"], "")
        if failure is not None:
            raise failure
        assert state is not None
        return state


class FakeTelegram:
    def __init__(self, db: Database, clock: PersistentFakeClock):
        self.db = db
        self.clock = clock

    def send(self, text: str) -> None:
        now = self.clock.now()
        failure: UpstreamError | None = None
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO fake_calls(service, method, detail, at) "
                "VALUES ('telegram', 'sendMessage', ?, ?)",
                (f"chars={len(text)}", now),
            )
            remaining = FakeControl._control(conn, "telegram_failures")
            if remaining > 0:
                FakeControl._set_control(conn, "telegram_failures", remaining - 1)
                failure = UpstreamError(
                    "transient", "Telegram is temporarily unavailable"
                )
            else:
                conn.execute(
                    "INSERT INTO fake_telegram_messages(text, at) VALUES (?, ?)",
                    (text, now),
                )
        if failure is not None:
            raise failure
