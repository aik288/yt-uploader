from __future__ import annotations

import hashlib
import os
import time

import pytest

from tests.helpers import SECRET, ApiHarness
from yt_uploader_server.config import CHUNK_SIZE


def data_of(size: int, seed: bytes = b"x") -> bytes:
    pattern = hashlib.sha256(seed).digest()
    return (pattern * (size // len(pattern) + 1))[:size]


def calls_of(state: dict, service: str, method: str) -> list[dict]:
    return [
        call
        for call in state["calls"]
        if call["service"] == service and call["method"] == method
    ]


def messages(state: dict) -> list[str]:
    return [item["text"] for item in state["telegram_messages"]]


def issue_messages(state: dict) -> list[str]:
    return [text for text in messages(state) if text.startswith("There's an issue")]


def advance_to_job_due(harness: ApiHarness, upload_id: str, extra: float = 0.1) -> None:
    job = harness.job(upload_id)
    assert job["next_attempt_at"] is not None, job
    now = harness.fake_state()["now"]
    seconds = max(0.0, float(job["next_attempt_at"]) - now + extra)
    harness.advance(seconds)


# --------------------------------------------------------------------- auth


def test_every_route_requires_secret_and_failed_attempts_are_throttled(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        # Every route, including docs and fake controls, requires the secret.
        assert h.c.get("/uploads").status_code == 401
        assert h.get("/auth/check").status_code == 204
        assert h.c.get("/healthz").status_code == 401
        assert h.get("/auth/check").status_code == 204
        assert h.c.get("/docs").status_code == 401
        assert h.get("/auth/check").status_code == 204
        assert h.c.get("/fake/state").status_code == 401
        assert h.get("/auth/check").status_code == 204
        assert (
            h.c.get("/uploads", headers={"Authorization": "Bearer wrong"}).status_code
            == 401
        )
        assert h.get("/auth/check").status_code == 204
        assert h.get("/docs").status_code == 404
        assert h.get("/healthz").json() == {"ok": True}

        for _ in range(5):
            response = h.c.get(
                "/uploads", headers={"Authorization": "Bearer wrong"}
            )
            assert response.status_code == 401
        blocked = h.get("/uploads")
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) == 900
        # Even the right key is refused until the block expires.
        assert h.post("/fake/advance", json={"seconds": 1}).status_code == 429

        h.advance_without_auth(899)
        assert h.get("/uploads").status_code == 429
        h.advance_without_auth(1)
        assert h.get("/auth/check").status_code == 204

        # A successful request clears earlier failures for that source.
        for _ in range(3):
            assert (
                h.c.get(
                    "/uploads", headers={"Authorization": "Bearer wrong"}
                ).status_code
                == 401
            )
        assert h.get("/auth/check").status_code == 204
        for _ in range(3):
            assert (
                h.c.get(
                    "/uploads", headers={"Authorization": "Bearer wrong"}
                ).status_code
                == 401
            )
        assert h.get("/auth/check").status_code == 204


def test_auth_header_scheme_is_required(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        assert (
            h.c.get(
                "/uploads", headers={"Authorization": SECRET}
            ).status_code
            == 401
        )
        assert (
            h.c.get(
                "/uploads", headers={"Authorization": f"Basic {SECRET}"}
            ).status_code
            == 401
        )
        assert (
            h.c.get(
                "/uploads", headers={"Authorization": f"bearer {SECRET}"}
            ).status_code
            == 200
        )


# --------------------------------------------------------------- validation


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"privacy": "public"}, "privacy"),
        ({"privacy": "Private"}, "privacy"),
        ({"privacy": ""}, "privacy"),
        ({"title": ""}, "title"),
        ({"title": "   "}, "title"),
        ({"title": "x" * 101}, "title"),
        ({"title": "bad < title"}, "title"),
        ({"title": "bad > title"}, "title"),
        ({"description": "d" * 5001}, "description"),
        ({"sha256": "abc"}, "sha256"),
        ({"sha256": "z" * 64}, "sha256"),
        ({"size": 0}, "size"),
        ({"size": -5}, "size"),
        ({"size": True}, "size"),
        ({"filename": ""}, "filename"),
    ],
)
def test_invalid_metadata_is_rejected_before_creating_a_job(tmp_path, changes, expected):
    payload = {
        "filename": "clip.mp4",
        "size": 100,
        "sha256": "a" * 64,
        "title": "A title",
        "description": "",
        "privacy": "private",
    }
    payload.update(changes)
    with ApiHarness(tmp_path / "data") as h:
        response = h.post("/uploads", json=payload)
        assert response.status_code == 422, response.text
        assert expected in response.text.lower()
        assert h.get("/uploads").json() == []


def test_title_accepts_100_characters_and_description_5000(tmp_path):
    payload = {
        "filename": "clip.mkv",
        "size": 100,
        "sha256": "a" * 64,
        "title": "é" * 100,
        "description": "d" * 5000,
        "privacy": "unlisted",
    }
    with ApiHarness(tmp_path / "data") as h:
        assert h.post("/uploads", json=payload).status_code == 201


def test_size_over_configured_maximum_is_rejected(tmp_path):
    env = {"MAX_SIZE_GB": str(2000 / 1024**3)}
    with ApiHarness(tmp_path / "data", **env) as h:
        response = h.create(b"x" * 2001)
        assert response.status_code == 422
        assert "maximum" in response.text


def test_unknown_fields_and_invalid_json_types_are_rejected(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        base = {
            "filename": "clip.mp4",
            "size": 100,
            "sha256": "a" * 64,
            "title": "Title",
            "privacy": "private",
        }
        assert h.post("/uploads", json={**base, "extra": 1}).status_code == 422
        assert h.post("/uploads", json={**base, "size": "100"}).status_code == 422
        assert h.post("/uploads", json={**base, "size": 1.5}).status_code == 422


# ------------------------------------------------------------- happy paths


def test_upload_reaches_done_sends_all_steps_and_deletes_server_copy(tmp_path):
    data = data_of(1500)
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(
            data, title="Holiday", description="Clip description", privacy="unlisted"
        )
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"].startswith("https://youtu.be/")
        assert done["offset"] == len(data)
        assert done["privacy"] == "unlisted"
        assert done["error"] is None
        assert done["action_required"] is False

        state = h.fake_state()
        assert len(state["videos"]) == 1
        video = state["videos"][0]
        assert video["title"] == "Holiday"
        assert video["description"] == "Clip description"
        assert video["privacy"] == "unlisted"
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(calls_of(state, "youtube", "upload.put")) == 1
        assert len(calls_of(state, "youtube", "videos.list")) == 1
        texts = messages(state)
        assert any("Received: Holiday" in text for text in texts)
        assert any("File verified and queued" in text for text in texts)
        assert any("Upload started for" in text for text in texts)
        assert any("Verifying that YouTube finished processing" in text for text in texts)
        done_text = [text for text in texts if text.startswith("Uploaded to YouTube")][-1]
        assert "as unlisted: Holiday" in done_text
        assert done["youtube_url"] in done_text
        assert "A description" not in done_text
        assert os.listdir(tmp_path / "data" / "videos") == []
        assert os.listdir(tmp_path / "data" / "tmp") == []


def test_private_upload_sets_private_privacy(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(b"private video", title="Private one", privacy="private")
        done = h.wait_job(upload_id, "done")
        assert done["privacy"] == "private"
        assert h.fake_state()["videos"][0]["privacy"] == "private"
        assert "as private: Private one" in messages(h.fake_state())[-1]


def test_list_and_get_show_job_without_server_session_details(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(b"video", title="Listed")
        done = h.wait_job(upload_id, "done")
        listed = h.get("/uploads?limit=5")
        assert listed.status_code == 200
        items = listed.json()
        assert [item["id"] for item in items] == [upload_id]
        assert "youtube_session" not in items[0]
        assert "youtube_session" not in done
        assert h.get("/uploads?limit=0").status_code == 422
        assert h.get("/uploads/not-a-real-id").status_code == 404


# ---------------------------------------------------------------- duplicates


def test_duplicate_submit_is_idempotent_and_does_not_upload_twice(tmp_path):
    data = data_of(2000)
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(data, title="Same", description="Same", privacy="private")
        done = h.wait_job(upload_id, "done")
        response = h.create(
            data, title="Same", description="Same", privacy="private", filename="other.mp4"
        )
        assert response.status_code == 200
        again = response.json()
        assert again["id"] == upload_id
        assert again["status"] == "done"
        assert again["youtube_url"] == done["youtube_url"]
        time.sleep(0.05)
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(state["videos"]) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"privacy": "unlisted"},
        {"title": "Different title"},
        {"description": "Different description"},
        {"size": 2001},
    ],
)
def test_duplicate_hash_with_different_metadata_returns_conflict(tmp_path, changes):
    data = data_of(2000)
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(data, title="Original", description="Original", privacy="private")
        response = h.create(
            data,
            title=changes.get("title", "Original"),
            description=changes.get("description", "Original"),
            privacy=changes.get("privacy", "private"),
            sha256=hashlib.sha256(data).hexdigest() if "size" not in changes else hashlib.sha256(data).hexdigest(),
        )
        if "size" in changes:
            # Build a request with otherwise identical metadata but another size.
            payload = {
                "filename": "clip.mp4",
                "size": changes["size"],
                "sha256": hashlib.sha256(data).hexdigest(),
                "title": "Original",
                "description": "Original",
                "privacy": "private",
            }
            response = h.post("/uploads", json=payload)
        assert response.status_code == 409, response.text
        detail = response.json()["detail"]
        assert "different metadata" in detail["message"]
        assert detail["existing"]["id"] == upload_id
        assert detail["existing"]["privacy"] == "private"
        assert detail["existing"]["title"] == "Original"


# -------------------------------------------------------------- wrong hashes


def test_wrong_hash_resets_upload_and_correct_resend_succeeds(tmp_path):
    good = data_of(3000, b"good")
    bad = data_of(3000, b"bad")
    with ApiHarness(tmp_path / "data") as h:
        created = h.create(good, title="Hash check")
        assert created.status_code == 201
        upload_id = created.json()["id"]
        response = h.patch(
            f"/uploads/{upload_id}?offset=0", content=bad
        )
        assert response.status_code == 200

        failed = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "receiving"
                and job["offset"] == 0
                and job["error"]
                else None
            ),
            message="hash mismatch was not reported",
        )
        assert "SHA-256" in failed["error"]
        assert failed["action_required"] is False
        state = h.fake_state()
        assert calls_of(state, "youtube", "videos.insert") == []
        assert any("did not match its SHA-256" in text for text in messages(state))
        assert os.listdir(tmp_path / "data" / "videos") == []

        # Resending the bytes that actually match the declared hash succeeds.
        assert h.patch(f"/uploads/{upload_id}?offset=0", content=good).status_code == 200
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        assert len(h.fake_state()["videos"]) == 1


# ------------------------------------------------------------------- chunks


def test_chunk_offsets_are_enforced_and_resume_after_restart(tmp_path):
    data = data_of(CHUNK_SIZE + 1234, b"resume")
    dir_ = tmp_path / "data"
    with ApiHarness(dir_) as h:
        created = h.create(data, title="Large")
        upload_id = created.json()["id"]
        first = h.patch(
            f"/uploads/{upload_id}?offset=0", content=data[:CHUNK_SIZE]
        )
        assert first.status_code == 200
        assert first.json()["offset"] == CHUNK_SIZE
        assert first.json()["status"] == "receiving"

        wrong = h.patch(
            f"/uploads/{upload_id}?offset=0", content=data[:100]
        )
        assert wrong.status_code == 409
        assert wrong.json()["detail"]["offset"] == CHUNK_SIZE
        assert wrong.json()["detail"]["status"] == "receiving"
        assert h.job(upload_id)["offset"] == CHUNK_SIZE

        too_far = h.patch(
            f"/uploads/{upload_id}?offset={CHUNK_SIZE + 1}",
            content=data[CHUNK_SIZE + 1 : CHUNK_SIZE + 10],
        )
        assert too_far.status_code == 409
        assert too_far.json()["detail"]["offset"] == CHUNK_SIZE

        oversized = h.patch(
            f"/uploads/{upload_id}?offset=0", content=b"z" * (CHUNK_SIZE + 1)
        )
        assert oversized.status_code == 413
        assert h.job(upload_id)["offset"] == CHUNK_SIZE

    # A fresh app process reads the committed offset from SQLite and resumes.
    with ApiHarness(dir_) as h:
        resumed = h.job(upload_id)
        assert resumed["offset"] == CHUNK_SIZE
        assert resumed["status"] == "receiving"
        response = h.patch(
            f"/uploads/{upload_id}?offset={CHUNK_SIZE}",
            content=data[CHUNK_SIZE:],
        )
        assert response.status_code == 200
        assert response.json()["offset"] == len(data)
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(state["videos"]) == 1
        assert len(messages(state)) >= 5


def test_uncommitted_trailing_bytes_are_truncated_before_next_chunk(tmp_path):
    data = data_of(1000)
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.create(data).json()["id"]
        path = tmp_path / "data" / "videos" / upload_id
        path.write_bytes(b"garbage-bytes")
        response = h.patch(f"/uploads/{upload_id}?offset=0", content=data)
        assert response.status_code == 200
        h.wait_job(upload_id, "done")


# ------------------------------------------------------------- quote and disk


def test_quota_keeps_upload_queued_then_continues_after_reset(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        h.configure_fake(quota_failures=1)
        upload_id = h.submit(b"quota video", title="Quota")
        waiting = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "queued"
                and job["error"]
                and "quota" in job["error"].lower()
                and calls_of(h.fake_state(), "youtube", "videos.insert")
                else None
            ),
            message="quota did not leave the upload queued",
        )
        assert waiting["action_required"] is False
        assert waiting["next_attempt_at"] > h.fake_state()["now"]
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == 1
        assert any("quota" in text.lower() for text in messages(h.fake_state()))
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        # Time before the reset does not cause another attempt.
        h.advance(10)
        time.sleep(0.05)
        assert h.job(upload_id)["status"] == "queued"
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == 1

        advance_to_job_due(h, upload_id, extra=1)
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 2
        assert len(state["videos"]) == 1
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_disk_space_is_checked_and_reservations_count_against_it(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        storage = h.c.app.state.storage
        storage.free_bytes = lambda: 999
        assert h.create(b"x" * 1000).status_code == 507
        assert h.get("/uploads").json() == []

        storage.free_bytes = lambda: 5000
        first = h.create(data_of(1000, b"first"))
        assert first.status_code == 201
        second = h.create(data_of(4500, b"second"))
        assert second.status_code == 507
        assert "disk space" in second.text.lower()

        storage.free_bytes = lambda: 5500
        assert h.create(data_of(4500, b"second")).status_code == 201

        # A completed upload releases its local reservation. The second upload
        # is still at offset zero and reserves 4500 bytes; only a further 500
        # byte upload can fit after the first one completes.
        done_id = first.json()["id"]
        h.upload_chunks(done_id, data_of(1000, b"first"))
        h.wait_job(done_id, "done")
        storage.free_bytes = lambda: 5000
        assert h.create(data_of(500, b"third")).status_code == 201


# ------------------------------------------------------- YouTube interruption


def test_dropped_upload_chunk_resumes_same_session_without_duplicate(tmp_path):
    data = data_of(CHUNK_SIZE + 5000, b"drop")
    with ApiHarness(tmp_path / "data") as h:
        h.configure_fake(drop_upload_chunks=1)
        upload_id = h.submit(data, title="Dropped response")
        failed = h.wait_job(upload_id, "retry_wait")
        assert failed["action_required"] is False
        assert "interrupted" in failed["error"]
        state = h.fake_state()
        assert state["sessions"][0]["received"] == CHUNK_SIZE
        assert calls_of(state, "youtube", "upload.query") == []

        advance_to_job_due(h, upload_id)
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(calls_of(state, "youtube", "upload.query")) == 1
        assert len(calls_of(state, "youtube", "upload.put")) == 2
        assert len(state["videos"]) == 1
        assert any("Retry: resuming YouTube upload" in text for text in messages(state))


def test_restart_mid_upload_queries_persisted_session_and_does_not_duplicate(tmp_path):
    data = data_of(CHUNK_SIZE + 5000, b"restart")
    dir_ = tmp_path / "data"
    with ApiHarness(dir_) as h:
        h.configure_fake(drop_upload_chunks=1)
        upload_id = h.submit(data, title="Restart")
        h.wait_job(upload_id, "retry_wait")
        state = h.fake_state()
        assert state["sessions"][0]["received"] == CHUNK_SIZE

        # Simulate a process dying after YouTube accepted the chunk but before
        # the worker could commit the new offset or receive the response.
        db = h.c.app.state.db
        with db.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'uploading', stage = 'upload', "
                "upload_synced = 1, needs_action = 0, action_kind = NULL, error = NULL, "
                "next_attempt_at = ? WHERE id = ?",
                (h.c.app.state.clock.now(), upload_id),
            )

    with ApiHarness(dir_) as h:
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(calls_of(state, "youtube", "upload.query")) == 1
        assert len(calls_of(state, "youtube", "upload.put")) == 2
        assert state["sessions"][0]["received"] == len(data)
        assert len(state["videos"]) == 1
        assert len([t for t in messages(state) if t.startswith("Upload started")]) == 1
        assert os.listdir(dir_ / "videos") == []


# ----------------------------------------------------------- processing wait


def test_verification_waits_for_processed_and_does_not_reupload(tmp_path):
    env = {"PROCESSING_POLL_SECONDS": "10", "PROCESSING_MAX_POLL_SECONDS": "40"}
    with ApiHarness(tmp_path / "data", **env) as h:
        h.configure_fake(process_polls=2)
        upload_id = h.submit(b"processing video", title="Slow processing")
        first = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "verifying"
                and job["next_attempt_at"] is not None
                and calls_of(h.fake_state(), "youtube", "videos.list")
                else None
            ),
            message="verification did not poll YouTube",
        )
        # The first poll consumed one of the two slow responses.
        assert h.fake_state()["videos"][0]["polls_remaining"] == 1
        assert not any(
            text.startswith("Uploaded to YouTube") for text in messages(h.fake_state())
        )
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        advance_to_job_due(h, upload_id)
        second = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "verifying"
                and len(calls_of(h.fake_state(), "youtube", "videos.list")) >= 2
                else None
            ),
            message="second processing check did not happen",
        )
        assert second["youtube_url"]
        assert not any(
            text.startswith("Uploaded to YouTube") for text in messages(h.fake_state())
        )
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]
        assert h.fake_state()["videos"][0]["polls_remaining"] == 0

        advance_to_job_due(h, upload_id)
        done = h.wait_job(upload_id, "done")
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(calls_of(state, "youtube", "upload.put")) == 1
        assert len(calls_of(state, "youtube", "videos.list")) == 3
        assert len(state["videos"]) == 1
        assert any(
            text.startswith("Uploaded to YouTube as unlisted: Slow processing")
            for text in messages(state)
        )
        assert done["youtube_url"] in messages(state)[-1]
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_done_message_failure_keeps_file_and_done_is_not_retracted(tmp_path):
    env = {
        "PROCESSING_POLL_SECONDS": "10",
        "PROCESSING_MAX_POLL_SECONDS": "100",
        "RETRY_BASE_SECONDS": "5",
        "RETRY_INTERVAL_SECONDS": "100",
    }
    with ApiHarness(tmp_path / "data", **env) as h:
        h.configure_fake(process_polls=1)
        upload_id = h.submit(b"telegram failure", title="Telegram down")
        first = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "verifying"
                and calls_of(h.fake_state(), "youtube", "videos.list")
                else None
            ),
            message="verification poll did not run",
        )
        assert h.fake_state()["videos"][0]["polls_remaining"] == 0

        # Make the next Telegram delivery fail. Earlier step messages have
        # already been sent before the first verification poll ran.
        h.configure_fake(telegram_failures=1)
        advance_to_job_due(h, upload_id)
        h.wait_until(
            lambda: len(calls_of(h.fake_state(), "youtube", "videos.list")) >= 2
        )
        # Give the worker time to attempt the done notification and stop.
        time.sleep(0.1)
        job = h.job(upload_id)
        assert job["status"] == "verifying"
        assert job["youtube_url"]
        assert not any(
            text.startswith("Uploaded to YouTube") for text in messages(h.fake_state())
        )
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        advance_to_job_due(h, upload_id, extra=0.5)
        done = h.wait_job(upload_id, "done")
        state = h.fake_state()
        assert done["youtube_url"] in messages(state)[-1]
        assert messages(state)[-1].startswith("Uploaded to YouTube as unlisted")
        assert len(calls_of(state, "youtube", "videos.insert")) == 1
        assert len(calls_of(state, "youtube", "upload.put")) == 1
        assert os.listdir(tmp_path / "data" / "videos") == []


# ----------------------------------------------------------- action required


def test_revoked_token_pauses_and_says_action_needed_in_first_message(tmp_path):
    env = {"FAILURE_WARNING_SECONDS": "1000", "RETRY_INTERVAL_SECONDS": "100"}
    with ApiHarness(tmp_path / "data", **env) as h:
        h.configure_fake(revoked=1)
        upload_id = h.submit(b"auth failure", title="Revoked")
        failed = h.wait_job(upload_id, "retry_wait")
        assert failed["action_required"] is True
        assert "revoked" in failed["error"].lower()
        texts = messages(h.fake_state())
        action = [text for text in texts if text.startswith("Action needed")]
        assert action, texts
        assert "Revoked" in action[0] and "revoked" in action[0].lower()
        assert "Action" not in texts[0]  # the received message came first

        calls_before = len(calls_of(h.fake_state(), "youtube", "videos.insert"))
        h.advance(900)
        time.sleep(0.08)
        assert h.job(upload_id)["status"] == "retry_wait"
        assert h.job(upload_id)["action_required"] is True
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == calls_before
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        h.configure_fake(revoked=0)
        assert h.post(f"/uploads/{upload_id}/retry").status_code == 200
        done = h.wait_job(upload_id, "done")
        assert done["youtube_url"]
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 2
        assert len(state["videos"]) == 1
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_restart_resumes_an_auth_paused_job_but_not_a_rejected_one(tmp_path):
    dir_ = tmp_path / "data"
    env = {"FAILURE_WARNING_SECONDS": "1000", "RETRY_INTERVAL_SECONDS": "100"}
    with ApiHarness(dir_, **env) as h:
        h.configure_fake(revoked=1)
        auth_id = h.submit(b"auth restart", title="Auth restart")
        h.wait_job(auth_id, "retry_wait")
        assert h.job(auth_id)["action_required"] is True

        h.configure_fake(revoked=0, reject_videos=1)
        rejected_id = h.submit(b"rejected restart", title="Rejected restart")
        rejected = h.wait_job(rejected_id, "retry_wait")
        h.wait_until(
            lambda: h.job(rejected_id)["error"]
            and "reject" in h.job(rejected_id)["error"].lower()
        )
        assert h.job(rejected_id)["action_required"] is True
        # Rejection is already recorded. Turn the global fake control back off
        # so the auth-paused upload can succeed after the restart.
        h.configure_fake(revoked=0, reject_videos=0)

    with ApiHarness(dir_, **env) as h:
        h.wait_job(auth_id, "done")
        time.sleep(0.1)
        still = h.job(rejected_id)
        assert still["status"] == "retry_wait"
        assert still["action_required"] is True
        state = h.fake_state()
        assert len(state["videos"]) == 2
        # Two recorded insert attempts for the initially revoked job (the first
        # was rejected before a session existed) and one for the rejected job.
        assert len(calls_of(state, "youtube", "videos.insert")) == 3
        assert os.listdir(dir_ / "videos") == [rejected_id]

        # The first message was already action-needed. Clearing the rejection
        # and explicitly retrying only rechecks verification, never re-uploads.
        h.configure_fake(reject_videos=0)
        assert h.post(f"/uploads/{rejected_id}/retry").status_code == 200
        h.wait_job(rejected_id, "done")
        state = h.fake_state()
        assert len(calls_of(state, "youtube", "videos.insert")) == 3
        assert len(state["videos"]) == 2
        assert os.listdir(dir_ / "videos") == []


def test_rejected_video_keeps_file_and_repeats_issue_alert_after_threshold(tmp_path):
    env = {
        "FAILURE_WARNING_SECONDS": "100",
        "RETRY_INTERVAL_SECONDS": "1000",
        "RETRY_BASE_SECONDS": "10",
    }
    with ApiHarness(tmp_path / "data", **env) as h:
        h.configure_fake(reject_videos=1)
        upload_id = h.submit(b"rejected video", title="Policy")
        rejected = h.wait_until(
            lambda: (
                job
                if (job := h.job(upload_id))["status"] == "retry_wait"
                and job["action_required"]
                and job["error"]
                and "reject" in job["error"].lower()
                else None
            ),
            message="rejection was not reported",
        )
        assert "rejected" in rejected["error"].lower()
        first_messages = messages(h.fake_state())
        assert any(
            text.startswith("Action needed") and "rejected" in text.lower()
            for text in first_messages
        )
        assert issue_messages(h.fake_state()) == []
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        # Before seven days there are no issue alerts and no automatic re-upload.
        h.advance(50)
        time.sleep(0.08)
        assert issue_messages(h.fake_state()) == []
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == 1

        h.advance(50.1)
        h.wait_until(lambda: len(issue_messages(h.fake_state())) == 1)
        issue = issue_messages(h.fake_state())[0]
        assert "Policy" in issue and "still needed" in issue
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == 1

        # Issue alerts repeat only after the configured retry interval.
        h.advance(500)
        time.sleep(0.08)
        assert len(issue_messages(h.fake_state())) == 1
        h.advance(501)
        h.wait_until(lambda: len(issue_messages(h.fake_state())) == 2)
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]
        assert len(calls_of(h.fake_state(), "youtube", "videos.insert")) == 1


def test_cancel_removes_file_and_allows_new_metadata_then_done_cannot_cancel(tmp_path):
    data = data_of(1200)
    with ApiHarness(tmp_path / "data") as h:
        h.configure_fake(reject_videos=1)
        upload_id = h.submit(data, title="Rejected title", privacy="private")
        h.wait_until(
            lambda: h.job(upload_id)["action_required"]
            and "reject" in (h.job(upload_id)["error"] or "").lower()
        )
        assert os.listdir(tmp_path / "data" / "videos") == [upload_id]

        cancelled = h.post(f"/uploads/{upload_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        assert os.listdir(tmp_path / "data" / "videos") == []
        assert all(item["id"] != upload_id for item in h.get("/uploads").json())

        # The hash can now be submitted with different metadata and is uploaded once.
        h.configure_fake(reject_videos=0)
        created = h.create(data, title="Corrected title", privacy="unlisted", description="")
        assert created.status_code == 201
        assert created.json()["id"] != upload_id
        new_id = created.json()["id"]
        h.upload_chunks(new_id, data)
        h.wait_job(new_id, "done")
        assert h.post(f"/uploads/{new_id}/cancel").status_code == 409
        assert os.listdir(tmp_path / "data" / "videos") == []


def test_retry_rejects_states_that_are_not_waiting(tmp_path):
    with ApiHarness(tmp_path / "data") as h:
        data = data_of(400)
        upload_id = h.create(data).json()["id"]
        assert h.post(f"/uploads/{upload_id}/retry").status_code == 409
        h.upload_chunks(upload_id, data)
        h.wait_job(upload_id, "done")
        assert h.post(f"/uploads/{upload_id}/retry").status_code == 409
        assert h.post("/uploads/missing/retry").status_code == 404
        assert h.post("/uploads/missing/cancel").status_code == 404


def test_rejected_chunk_conflict_still_wakes_worker(tmp_path):
    # A duplicate/conflicting PATCH after a lost response races the worker.
    # Even when commit_chunk raises (409), the request must wake the worker so
    # due jobs cannot be stranded waiting for another request.
    data = data_of(1200)
    with ApiHarness(tmp_path / "data") as h:
        upload_id = h.submit(data)
        h.wait_job(upload_id, "done")
        worker = h.c.app.state.worker
        original_wake = worker.wake
        calls: list[int] = []

        def spy_wake():
            calls.append(1)
            original_wake()

        worker.wake = spy_wake
        response = h.patch(
            f"/uploads/{upload_id}?offset=0",
            content=data,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert response.status_code == 409
        assert calls == [1]
