from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL,
    filename TEXT NOT NULL,
    size INTEGER NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    privacy TEXT NOT NULL,
    status TEXT NOT NULL,
    stage TEXT NOT NULL,
    offset INTEGER NOT NULL DEFAULT 0,
    youtube_session TEXT,
    youtube_offset INTEGER NOT NULL DEFAULT 0,
    youtube_video_id TEXT,
    youtube_url TEXT,
    upload_synced INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    needs_action INTEGER NOT NULL DEFAULT 0,
    action_kind TEXT,
    next_attempt_at REAL,
    failure_started_at REAL,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    last_issue_at REAL,
    poll_checks INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active_sha256
    ON jobs(sha256) WHERE status != 'cancelled';
CREATE INDEX IF NOT EXISTS jobs_due
    ON jobs(status, stage, next_attempt_at);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    created_at REAL NOT NULL,
    sent_at REAL,
    next_attempt_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS notifications_pending
    ON notifications(sent_at, id);

CREATE TABLE IF NOT EXISTS auth_failures (
    ip TEXT PRIMARY KEY,
    failures INTEGER NOT NULL,
    window_start REAL NOT NULL,
    blocked_until REAL
);

CREATE TABLE IF NOT EXISTS fake_clock (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    now REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fake_control (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fake_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    service TEXT NOT NULL,
    method TEXT NOT NULL,
    detail TEXT NOT NULL,
    at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS fake_upload_sessions (
    uri TEXT PRIMARY KEY,
    total INTEGER NOT NULL,
    received INTEGER NOT NULL DEFAULT 0,
    video_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    privacy TEXT NOT NULL DEFAULT 'private'
);

CREATE TABLE IF NOT EXISTS fake_videos (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    privacy TEXT NOT NULL,
    polls_remaining INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fake_telegram_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    at REAL NOT NULL
);
"""


class Database:
    """One connection guarded by a re-entrant lock.

    All uses are short transactions. Network and large file operations happen
    outside these transactions.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._lock = threading.RLock()
        self.connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            isolation_level=None,
            timeout=30,
        )
        self.connection.row_factory = sqlite3.Row
        with self._lock:
            self.connection.execute("PRAGMA journal_mode=WAL")
            self.connection.execute("PRAGMA synchronous=FULL")
            self.connection.execute("PRAGMA foreign_keys=ON")
            self.connection.execute("PRAGMA busy_timeout=30000")
            self.connection.executescript(SCHEMA)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except BaseException:
                self.connection.execute("ROLLBACK")
                raise
            else:
                self.connection.execute("COMMIT")

    def query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self.connection.execute(sql, params).fetchall())

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        with self._lock:
            return self.connection.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self.connection.close()
