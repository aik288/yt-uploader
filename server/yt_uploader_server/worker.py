from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as datetime_time, timedelta, timezone
from zoneinfo import ZoneInfo

from .config import CHUNK_SIZE, Config
from .errors import UpstreamError
from .service import UploadService, enqueue_notification

logger = logging.getLogger("yt_uploader.worker")
PACIFIC = ZoneInfo("America/Los_Angeles")


def utc_text(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def quota_reset_at(now: float) -> float:
    local = datetime.fromtimestamp(now, timezone.utc).astimezone(PACIFIC)
    tomorrow = local.date() + timedelta(days=1)
    midnight = datetime.combine(tomorrow, datetime_time.min, tzinfo=PACIFIC)
    # A small delay avoids racing the quota reset boundary.
    return midnight.timestamp() + 30.0


def _clean_error(message: str) -> str:
    compact = " ".join(str(message).split())
    return compact[:400] or "Unknown error"


class Worker(threading.Thread):
    def __init__(
        self,
        config: Config,
        service: UploadService,
        youtube,
        telegram,
        clock,
        *,
        fake_clock: bool,
    ):
        super().__init__(name="yt-uploader-worker", daemon=True)
        self.config = config
        self.service = service
        self.db = service.db
        self.storage = service.storage
        self.youtube = youtube
        self.telegram = telegram
        self.clock = clock
        self.fake_clock = fake_clock
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self.last_heartbeat = time.monotonic()

    def wake(self) -> None:
        self._wake_event.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def run(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            busy = False
            try:
                busy = self.tick()
                self.last_heartbeat = time.monotonic()
            except Exception as exc:  # noqa: BLE001 - keep the worker alive
                # Log only the class for unexpected failures; upstream errors are
                # converted to safe messages before reaching here.
                logger.error("Worker tick failed: %s", type(exc).__name__)
            if self._stop_event.is_set():
                break
            if busy:
                continue
            self._wake_event.wait(self._wait_timeout())

    def _wait_timeout(self) -> float | None:
        if self.fake_clock:
            return None
        now = self.clock.now()
        row = self.db.one(
            "SELECT MIN(next_at) AS next_at FROM ("
            "SELECT next_attempt_at AS next_at FROM jobs WHERE next_attempt_at IS NOT NULL "
            "AND status IN ('queued','uploading','verifying','retry_wait','receiving') "
            "UNION ALL "
            "SELECT next_attempt_at AS next_at FROM notifications WHERE sent_at IS NULL)"
        )
        if row is None or row["next_at"] is None:
            return 5.0
        return max(0.05, min(5.0, float(row["next_at"]) - now))

    # ------------------------------------------------------------- one tick
    def tick(self) -> bool:
        if self._process_notification():
            return True
        if self._process_job():
            return True
        return False

    # -------------------------------------------------------- notifications
    def _process_notification(self) -> bool:
        row = self.db.one(
            "SELECT * FROM notifications WHERE sent_at IS NULL ORDER BY id LIMIT 1"
        )
        if row is None:
            return False
        now = self.clock.now()
        if float(row["next_attempt_at"]) > now:
            return False
        attempts = int(row["attempts"]) + 1
        try:
            self.telegram.send(row["text"])
        except UpstreamError as exc:
            delay = self._retry_delay(attempts)
            if exc.retry_after:
                delay = max(delay, exc.retry_after)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE notifications SET attempts = ?, last_error = ?, "
                    "next_attempt_at = ? WHERE id = ? AND sent_at IS NULL",
                    (attempts, _clean_error(exc.message), now + delay, row["id"]),
                )
            logger.warning(
                "Notification %s delivery failed (%s); will retry", row["id"], exc.kind
            )
            return True
        except Exception as exc:  # noqa: BLE001
            delay = self._retry_delay(attempts)
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE notifications SET attempts = ?, last_error = ?, "
                    "next_attempt_at = ? WHERE id = ? AND sent_at IS NULL",
                    (attempts, type(exc).__name__, now + delay, row["id"]),
                )
            logger.warning("Notification %s delivery failed unexpectedly", row["id"])
            return True
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE notifications SET sent_at = ?, attempts = ?, last_error = NULL "
                "WHERE id = ? AND sent_at IS NULL",
                (now, attempts, row["id"]),
            )
        return True

    def _retry_delay(self, attempt: int) -> float:
        exponent = min(max(0, attempt - 1), 30)
        return min(
            self.config.retry_interval_seconds,
            self.config.retry_base_seconds * (2**exponent),
        )

    # --------------------------------------------------------------- jobs
    def _process_job(self) -> bool:
        now = self.clock.now()
        rows = self.db.query(
            "SELECT id FROM jobs WHERE next_attempt_at IS NOT NULL AND next_attempt_at <= ? "
            "AND ("
            "(status = 'receiving' AND stage = 'hash') OR "
            "(status IN ('queued','uploading','verifying','retry_wait') "
            "AND stage IN ('upload','verify','finalize'))"
            ") ORDER BY next_attempt_at, created_at LIMIT 50",
            (now,),
        )
        for candidate in rows:
            upload_id = str(candidate["id"])
            lock = self.service.locks.for_job(upload_id)
            if not lock.acquire(blocking=False):
                continue
            try:
                row = self.db.one("SELECT * FROM jobs WHERE id = ?", (upload_id,))
                if row is None or not self._is_due(row, self.clock.now()):
                    continue
                self._process_locked(row, self.clock.now())
                return True
            finally:
                lock.release()
        return False

    @staticmethod
    def _is_due(row, now: float) -> bool:
        if row["next_attempt_at"] is None or float(row["next_attempt_at"]) > now:
            return False
        if row["status"] == "receiving":
            return row["stage"] == "hash"
        return row["status"] in {"queued", "uploading", "verifying", "retry_wait"} and row[
            "stage"
        ] in {"upload", "verify", "finalize"}

    def _process_locked(self, row, now: float) -> None:
        if row["needs_action"]:
            self._action_alert(row, now)
            return
        stage = row["stage"]
        if stage == "hash":
            self._step_hash(row, now)
        elif stage == "upload":
            self._step_upload(row, now)
        elif stage == "verify":
            self._step_verify(row, now)
        elif stage == "finalize":
            self._step_finalize(row, now)

    @staticmethod
    def _label(row) -> str:
        return f'"{row["title"]}"'

    def _record_failure(
        self,
        upload_id: str,
        stage: str,
        kind: str,
        message: str,
        now: float,
        *,
        clear_upload_sync: bool = False,
    ) -> None:
        error = _clean_error(message)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
            if row is None or row["status"] in {"cancelled", "done"}:
                return
            failure_started = (
                float(row["failure_started_at"])
                if row["failure_started_at"] is not None
                else now
            )
            failures = int(row["consecutive_failures"]) + 1
            previous_issue = row["last_issue_at"]
            last_issue = float(previous_issue) if previous_issue is not None else None
            age = now - failure_started
            interval = self.config.retry_interval_seconds
            issue_due = age >= self.config.failure_warning_seconds and (
                last_issue is None or now - last_issue >= interval
            )
            needs_action = kind != "transient"
            label = self._label(row)
            if issue_due:
                last_issue = now
                if needs_action:
                    text = (
                        f"There's an issue with {label}: {error} "
                        "Action is still needed."
                    )
                else:
                    text = (
                        f"There's an issue with {label}: {error} "
                        "Automatic retries continue."
                    )
                notification_kind = "issue"
            elif needs_action:
                text = f"Action needed for {label}: {error}"
                notification_kind = "action"
            else:
                text = f"Upload error for {label}: {error} A retry is scheduled."
                notification_kind = "error"

            if needs_action:
                action_kind = kind
                if issue_due:
                    next_attempt = now + interval
                elif age >= self.config.failure_warning_seconds and last_issue is not None:
                    next_attempt = last_issue + interval
                else:
                    next_attempt = failure_started + self.config.failure_warning_seconds
            else:
                action_kind = None
                exponent = min(max(0, failures - 1), 30)
                delay = min(
                    interval,
                    self.config.retry_base_seconds * (2**exponent),
                )
                next_attempt = now + delay
                if not issue_due:
                    text += f" Next retry: {utc_text(next_attempt)}."

            extra = ", upload_synced = 0" if clear_upload_sync else ""
            conn.execute(
                "UPDATE jobs SET status = 'retry_wait', stage = ?, error = ?, "
                "needs_action = ?, action_kind = ?, next_attempt_at = ?, "
                "failure_started_at = ?, consecutive_failures = ?, last_issue_at = ?, "
                "updated_at = ?" + extra + " WHERE id = ?",
                (
                    stage,
                    error,
                    1 if needs_action else 0,
                    action_kind,
                    next_attempt,
                    failure_started,
                    failures,
                    last_issue,
                    now,
                    upload_id,
                ),
            )
            enqueue_notification(conn, upload_id, notification_kind, text, now)

    def _record_quota(self, upload_id: str, stage: str, message: str, now: float) -> None:
        error = _clean_error(message)
        next_attempt = quota_reset_at(now)
        with self.db.transaction() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
            if row is None or row["status"] in {"cancelled", "done"}:
                return
            status = "queued" if stage == "upload" else "verifying"
            conn.execute(
                "UPDATE jobs SET status = ?, stage = ?, error = ?, needs_action = 0, "
                "action_kind = NULL, next_attempt_at = ?, upload_synced = 0, "
                "updated_at = ? WHERE id = ?",
                (status, stage, error, next_attempt, now, upload_id),
            )
            if status == "queued":
                text = (
                    f"YouTube daily quota is exhausted for {self._label(row)}. "
                    "The upload remains queued until the quota resets."
                )
            else:
                text = (
                    f"YouTube daily quota is exhausted while checking {self._label(row)}. "
                    "The verification check is queued until the quota resets."
                )
            enqueue_notification(conn, upload_id, "quota", text, now)

    def _action_alert(self, row, now: float) -> None:
        upload_id = str(row["id"])
        failure_started = (
            float(row["failure_started_at"])
            if row["failure_started_at"] is not None
            else now
        )
        previous_issue = row["last_issue_at"]
        last_issue = float(previous_issue) if previous_issue is not None else None
        interval = self.config.retry_interval_seconds
        due = now - failure_started >= self.config.failure_warning_seconds and (
            last_issue is None or now - last_issue >= interval
        )
        if not due:
            if last_issue is not None:
                next_attempt = last_issue + interval
            else:
                next_attempt = failure_started + self.config.failure_warning_seconds
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET next_attempt_at = ?, updated_at = ? WHERE id = ?",
                    (next_attempt, now, upload_id),
                )
            return
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
            if current is None or not current["needs_action"]:
                return
            text = (
                f"There's an issue with {self._label(current)}: {current['error']} "
                "Action is still needed."
            )
            conn.execute(
                "UPDATE jobs SET last_issue_at = ?, next_attempt_at = ?, updated_at = ? "
                "WHERE id = ?",
                (now, now + interval, now, upload_id),
            )
            enqueue_notification(conn, upload_id, "issue", text, now)

    # --------------------------------------------------------- hash stage
    def _step_hash(self, row, now: float) -> None:
        upload_id = str(row["id"])
        mismatch = False
        try:
            digest, total = self.storage.hash_file(upload_id)
            mismatch = digest != row["sha256"] or total != int(row["size"])
        except OSError:
            mismatch = True
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
            if current is None or current["status"] != "receiving" or current["stage"] != "hash":
                return
            if mismatch:
                try:
                    self.storage.delete_video(upload_id)
                except OSError:
                    pass
                message = (
                    "The received file did not match its SHA-256 hash. "
                    "The upload was reset; please send it again."
                )
                conn.execute(
                    "UPDATE jobs SET stage = 'receive', offset = 0, error = ?, "
                    "next_attempt_at = NULL, updated_at = ? WHERE id = ?",
                    (message, now, upload_id),
                )
                enqueue_notification(
                    conn,
                    upload_id,
                    "error",
                    f"Upload failed for {self._label(current)}: {message}",
                    now,
                )
                return
            conn.execute(
                "UPDATE jobs SET status = 'queued', stage = 'upload', next_attempt_at = ?, "
                "error = NULL, failure_started_at = NULL, consecutive_failures = 0, "
                "last_issue_at = NULL, needs_action = 0, action_kind = NULL, "
                "updated_at = ? WHERE id = ?",
                (now, now, upload_id),
            )
            enqueue_notification(
                conn,
                upload_id,
                "update",
                f"File verified and queued: {self._label(current)}",
                now,
            )

    # ------------------------------------------------------- upload stage
    def _step_upload(self, row, now: float) -> None:
        upload_id = str(row["id"])
        if row["status"] != "uploading":
            prefix = (
                "Retry: resuming YouTube upload for"
                if row["youtube_session"] is not None
                else "Upload started for"
            )
            with self.db.transaction() as conn:
                current = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                ).fetchone()
                if (
                    current is None
                    or current["stage"] != "upload"
                    or current["status"] == "uploading"
                    or current["status"] in {"cancelled", "done"}
                    or current["needs_action"]
                ):
                    return
                conn.execute(
                    "UPDATE jobs SET status = 'uploading', needs_action = 0, "
                    "action_kind = NULL, error = NULL, next_attempt_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (now, now, upload_id),
                )
                enqueue_notification(
                    conn, upload_id, "update", f"{prefix} {self._label(current)}.", now
                )
            return

        total = int(row["size"])
        session_uri = row["youtube_session"]
        try:
            if session_uri is None:
                session_uri = self.youtube.create_session(row)
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET youtube_session = ?, youtube_offset = 0, "
                        "upload_synced = 1, next_attempt_at = ?, updated_at = ? WHERE id = ?",
                        (session_uri, now, now, upload_id),
                    )
                return

            if not row["upload_synced"]:
                state = self.youtube.query_upload(session_uri, total)
                if state.video_id:
                    self._mark_uploaded(row, state.video_id, now)
                    return
                if state.offset >= total:
                    raise UpstreamError(
                        "transient",
                        "YouTube reported all bytes received but has not returned the video ID yet",
                    )
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET youtube_offset = ?, upload_synced = 1, "
                        "next_attempt_at = ?, updated_at = ? WHERE id = ?",
                        (state.offset, now, now, upload_id),
                    )
                return

            offset = int(row["youtube_offset"])
            if offset >= total:
                with self.db.transaction() as conn:
                    conn.execute(
                        "UPDATE jobs SET upload_synced = 0, next_attempt_at = ?, "
                        "updated_at = ? WHERE id = ?",
                        (now, now, upload_id),
                    )
                return
            end = min(offset + CHUNK_SIZE, total)
            state = self.youtube.upload_chunk(
                session_uri,
                offset,
                end,
                total,
                self.storage.video_path(upload_id),
            )
        except UpstreamError as exc:
            if exc.kind == "quota":
                self._record_quota(upload_id, "upload", exc.message, now)
            else:
                self._record_failure(
                    upload_id,
                    "upload",
                    exc.kind if exc.kind in {"transient", "auth", "permanent", "session_expired"} else "permanent",
                    exc.message,
                    now,
                    clear_upload_sync=True,
                )
            return

        if state.video_id:
            self._mark_uploaded(row, state.video_id, now)
            return
        if state.offset <= offset:
            self._record_failure(
                upload_id,
                "upload",
                "transient",
                "YouTube did not accept the uploaded chunk",
                now,
                clear_upload_sync=True,
            )
            return
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET youtube_offset = ?, upload_synced = ?, "
                "next_attempt_at = ?, error = NULL, updated_at = ? WHERE id = ?",
                (
                    state.offset,
                    1 if state.offset < total else 0,
                    now,
                    now,
                    upload_id,
                ),
            )

    def _mark_uploaded(self, row, video_id: str, now: float) -> None:
        upload_id = str(row["id"])
        with self.db.transaction() as conn:
            current = conn.execute("SELECT * FROM jobs WHERE id = ?", (upload_id,)).fetchone()
            if current is None or current["status"] in {"cancelled", "done"}:
                return
            conn.execute(
                "UPDATE jobs SET status = 'verifying', stage = 'verify', "
                "youtube_session = NULL, youtube_video_id = ?, youtube_url = ?, "
                "youtube_offset = ?, upload_synced = 0, poll_checks = 0, "
                "next_attempt_at = ?, error = NULL, failure_started_at = NULL, "
                "consecutive_failures = 0, last_issue_at = NULL, needs_action = 0, "
                "action_kind = NULL, updated_at = ? WHERE id = ?",
                (
                    video_id,
                    f"https://youtu.be/{video_id}",
                    int(current["size"]),
                    now,
                    now,
                    upload_id,
                ),
            )
            enqueue_notification(
                conn,
                upload_id,
                "update",
                f"YouTube upload finished for {self._label(current)}. "
                "Verifying that YouTube finished processing it.",
                now,
            )

    # ------------------------------------------------------- verify stage
    def _step_verify(self, row, now: float) -> None:
        upload_id = str(row["id"])
        if row["status"] != "verifying":
            with self.db.transaction() as conn:
                current = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                ).fetchone()
                if (
                    current is None
                    or current["stage"] != "verify"
                    or current["status"] in {"verifying", "cancelled", "done"}
                    or current["needs_action"]
                ):
                    return
                conn.execute(
                    "UPDATE jobs SET status = 'verifying', needs_action = 0, "
                    "action_kind = NULL, error = NULL, next_attempt_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (now, now, upload_id),
                )
                enqueue_notification(
                    conn,
                    upload_id,
                    "update",
                    f"Retry: checking YouTube processing for {self._label(current)}.",
                    now,
                )
            return

        video_id = row["youtube_video_id"]
        if not video_id:
            self._record_failure(
                upload_id,
                "verify",
                "permanent",
                "The YouTube video ID is missing; keeping the local file.",
                now,
            )
            return
        try:
            state = self.youtube.get_video(str(video_id))
        except UpstreamError as exc:
            if exc.kind == "quota":
                self._record_quota(upload_id, "verify", exc.message, now)
            else:
                kind = exc.kind if exc.kind in {"transient", "auth", "permanent"} else "permanent"
                self._record_failure(upload_id, "verify", kind, exc.message, now)
            return

        if not state.found:
            self._record_failure(
                upload_id,
                "verify",
                "transient",
                "YouTube did not return the uploaded video while checking processing.",
                now,
            )
            return

        if state.upload_status == "processed":
            if state.privacy_status is not None and state.privacy_status != row["privacy"]:
                self._record_failure(
                    upload_id,
                    "verify",
                    "permanent",
                    f"YouTube reports privacy '{state.privacy_status}' instead of "
                    f"'{row['privacy']}'. The privacy was not changed.",
                    now,
                )
                return
            with self.db.transaction() as conn:
                current = conn.execute(
                    "SELECT * FROM jobs WHERE id = ?", (upload_id,)
                ).fetchone()
                if current is None or current["status"] in {"cancelled", "done"}:
                    return
                url = current["youtube_url"] or f"https://youtu.be/{video_id}"
                conn.execute(
                    "UPDATE jobs SET stage = 'finalize', status = 'verifying', poll_checks = 0, "
                    "next_attempt_at = ?, error = NULL, failure_started_at = NULL, "
                    "consecutive_failures = 0, last_issue_at = NULL, needs_action = 0, "
                    "action_kind = NULL, updated_at = ? WHERE id = ?",
                    (now, now, upload_id),
                )
                enqueue_notification(
                    conn,
                    upload_id,
                    "done",
                    f"Uploaded to YouTube as {current['privacy']}: {current['title']}\n{url}",
                    now,
                )
            return

        if state.upload_status in {"rejected", "failed", "deleted"}:
            if state.upload_status == "rejected":
                kind = "rejected"
                detail = "YouTube rejected the video"
            else:
                kind = "permanent"
                detail = f"YouTube marked the video as {state.upload_status}"
            if state.failure_reason:
                detail += f": {state.failure_reason}"
            self._record_failure(upload_id, "verify", kind, detail + ".", now)
            return

        if state.upload_status in {"uploaded", "processing", ""}:
            checks = int(row["poll_checks"]) + 1
            delay = min(
                self.config.processing_max_poll_seconds,
                self.config.processing_poll_seconds * (2 ** min(checks, 12)),
            )
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET poll_checks = ?, next_attempt_at = ?, error = NULL, "
                    "failure_started_at = NULL, consecutive_failures = 0, last_issue_at = NULL, "
                    "needs_action = 0, action_kind = NULL, updated_at = ? WHERE id = ?",
                    (checks, now + delay, now, upload_id),
                )
            return

        self._record_failure(
            upload_id,
            "verify",
            "transient",
            f"YouTube returned an unexpected upload status '{state.upload_status}'.",
            now,
        )

    # ----------------------------------------------------- finalize stage
    def _step_finalize(self, row, now: float) -> None:
        upload_id = str(row["id"])
        if row["status"] != "verifying":
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET status = 'verifying', needs_action = 0, "
                    "action_kind = NULL, error = NULL, next_attempt_at = ?, updated_at = ? "
                    "WHERE id = ?",
                    (now, now, upload_id),
                )
                enqueue_notification(
                    conn,
                    upload_id,
                    "update",
                    f"Retry: finishing upload for {self._label(row)}.",
                    now,
                )
            return

        pending = self.db.one(
            "SELECT 1 FROM notifications WHERE job_id = ? "
            "AND kind = 'done' AND sent_at IS NULL ORDER BY id LIMIT 1",
            (upload_id,),
        )
        if pending is not None:
            # Telegram delivery is attempted strictly in outbox order. Wait for
            # the current head of the queue instead of spinning on a done
            # message that is blocked behind an older retry.
            head = self.db.one(
                "SELECT next_attempt_at FROM notifications WHERE sent_at IS NULL "
                "ORDER BY id LIMIT 1"
            )
            next_attempt = float(head["next_attempt_at"]) if head is not None else now
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET next_attempt_at = ?, updated_at = ? WHERE id = ?",
                    (next_attempt, now, upload_id),
                )
            return

        try:
            self.storage.delete_video(upload_id)
        except OSError:
            delay = min(
                self.config.retry_interval_seconds,
                self.config.retry_base_seconds,
            )
            with self.db.transaction() as conn:
                conn.execute(
                    "UPDATE jobs SET status = 'verifying', error = ?, next_attempt_at = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        "The server could not remove its local copy; retrying.",
                        now + delay,
                        now,
                        upload_id,
                    ),
                )
            return

        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'done', stage = 'none', error = NULL, "
                "needs_action = 0, action_kind = NULL, next_attempt_at = NULL, "
                "youtube_session = NULL, upload_synced = 0, updated_at = ? WHERE id = ?",
                (now, upload_id),
            )
