from __future__ import annotations

import json
import urllib.parse

import httpx
import pytest

from tests.helpers import make_config
from yt_uploader_server.errors import UpstreamError
from yt_uploader_server.telegram import RealTelegram
from yt_uploader_server.youtube import RealYouTube


def real_config(tmp_path):
    return make_config(
        tmp_path,
        FAKE_SERVICES="false",
        YOUTUBE_CLIENT_ID="client-id",
        YOUTUBE_CLIENT_SECRET="client-secret",
        YOUTUBE_REFRESH_TOKEN="refresh-token",
        TELEGRAM_BOT_TOKEN="123:bot-token",
        TELEGRAM_CHAT_ID="42",
    )


def token_response() -> httpx.Response:
    return httpx.Response(200, json={"access_token": "access-1", "expires_in": 3600})


def install_mock(client: RealYouTube, handler) -> None:
    client._http.close()
    client._http = httpx.Client(
        transport=httpx.MockTransport(handler), follow_redirects=False
    )


def test_youtube_resumable_protocol_metadata_and_ranges(tmp_path):
    requests: list[httpx.Request] = []
    session_uri = "https://upload.example/session?upload_id=opaque"
    video_file = tmp_path / "video.bin"
    video_file.write_bytes(b"0123456789abcdefghij0123456789")

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return token_response()
        assert request.headers["authorization"] == "Bearer access-1"
        if request.method == "POST" and request.url.path == "/upload/youtube/v3/videos":
            assert request.url.params["uploadType"] == "resumable"
            assert request.url.params["part"] == "snippet,status"
            assert request.headers["x-upload-content-length"] == "30"
            assert request.headers["x-upload-content-type"] == "application/octet-stream"
            payload = json.loads(request.content)
            assert payload == {
                "snippet": {"title": "My title", "description": "My description"},
                "status": {
                    "privacyStatus": "unlisted",
                    "selfDeclaredMadeForKids": False,
                },
            }
            return httpx.Response(200, headers={"Location": session_uri})
        if request.method == "PUT":
            assert str(request.url) == session_uri
            content_range = request.headers["content-range"]
            if content_range == "bytes */30":
                assert request.content == b""
                return httpx.Response(308, headers={"Range": "bytes=0-9"})
            if content_range == "bytes 10-19/30":
                assert request.content == b"abcdefghij"
                return httpx.Response(308, headers={"Range": "bytes=0-19"})
            if content_range == "bytes 20-29/30":
                assert request.content == b"0123456789"
                return httpx.Response(200, json={"id": "video-123"})
        raise AssertionError(f"unexpected request {request.method} {request.url}")

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    job = {
        "title": "My title",
        "description": "My description",
        "privacy": "unlisted",
        "size": 30,
    }
    assert client.create_session(job) == session_uri
    assert client.query_upload(session_uri, 30).offset == 10
    second = client.upload_chunk(session_uri, 10, 20, 30, video_file)
    assert second.offset == 20
    assert second.video_id is None
    final = client.upload_chunk(session_uri, 20, 30, 30, video_file)
    assert final.video_id == "video-123"
    assert final.offset == 30

    token_requests = [
        request for request in requests if request.url.host == "oauth2.googleapis.com"
    ]
    assert len(token_requests) == 1
    assert b"refresh_token=refresh-token" in token_requests[0].content
    assert b"client_secret=client-secret" in token_requests[0].content


def test_youtube_upload_chunk_reads_file_slice_and_returns_video_id(tmp_path):
    session_uri = "https://upload.example/session?upload_id=opaque"
    video_file = tmp_path / "video.bin"
    video_file.write_bytes(b"0123456789abcdefghij")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return token_response()
        assert request.headers["content-range"] == "bytes 10-19/20"
        assert request.headers["content-length"] == "10"
        assert request.content == b"abcdefghij"
        return httpx.Response(200, json={"id": "video-123"})

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    state = client.upload_chunk(session_uri, 10, 20, 20, video_file)
    assert state.offset == 20
    assert state.video_id == "video-123"


def test_youtube_retries_once_with_a_fresh_token_after_401(tmp_path):
    calls = []
    token_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_count
        if request.url.host == "oauth2.googleapis.com":
            token_count += 1
            return httpx.Response(
                200,
                json={"access_token": f"access-{token_count}", "expires_in": 3600},
            )
        calls.append(request.headers["authorization"])
        if len(calls) == 1:
            return httpx.Response(401, json={"error": {"message": "expired"}})
        return httpx.Response(200, json={"id": "video-1"})

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    state = client.upload_chunk(
        "https://upload.example/session", 0, 3, 3, _three_byte_file(tmp_path)
    )
    assert state.video_id == "video-1"
    assert calls == ["Bearer access-1", "Bearer access-2"]
    assert token_count == 2


def _three_byte_file(tmp_path):
    path = tmp_path / "three.bin"
    path.write_bytes(b"abc")
    return path


def test_youtube_revoked_refresh_token_is_action_needed_and_never_leaks_secrets(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": "invalid_grant",
                "error_description": "Token has been expired or revoked: refresh-token",
            },
        )

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    with pytest.raises(UpstreamError) as raised:
        client.create_session(
            {"title": "T", "description": "", "privacy": "private", "size": 1}
        )
    assert raised.value.kind == "auth"
    assert "revoked" in raised.value.message.lower()
    assert "refresh-token" not in raised.value.message
    assert "client-secret" not in raised.value.message


def test_youtube_quota_and_bad_request_classification(tmp_path):
    mode = {"value": "quota"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return token_response()
        if mode["value"] == "quota":
            return httpx.Response(
                403,
                json={
                    "error": {
                        "message": "quota exhausted",
                        "errors": [{"reason": "quotaExceeded"}],
                    }
                },
            )
        if mode["value"] == "server":
            return httpx.Response(503, text="unavailable")
        if mode["value"] == "expired":
            return httpx.Response(410)
        return httpx.Response(
            400,
            json={
                "error": {
                    "message": "Invalid title",
                    "errors": [{"reason": "invalidTitle"}],
                }
            },
        )

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    for value, kind in [
        ("quota", "quota"),
        ("server", "transient"),
        ("expired", "session_expired"),
        ("permanent", "permanent"),
    ]:
        mode["value"] = value
        with pytest.raises(UpstreamError) as raised:
            client.upload_chunk(
                "https://upload.example/session", 0, 1, 1, _three_byte_file(tmp_path)
            )
        assert raised.value.kind == kind, (value, raised.value)
        assert "access-1" not in raised.value.message


def test_youtube_query_without_range_starts_at_zero(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return token_response()
        assert request.headers["content-range"] == "bytes */10"
        return httpx.Response(308)

    client = RealYouTube(real_config(tmp_path))
    install_mock(client, handler)
    assert client.query_upload("https://upload.example/session", 10).offset == 0


def test_youtube_list_maps_processed_and_rejected(tmp_path):
    client = RealYouTube(real_config(tmp_path))
    result = {"items": [{"status": {"uploadStatus": "processed", "privacyStatus": "private"}}]}

    class Request:
        def list(self, **kwargs):
            assert kwargs == {"part": "status", "id": "vid"}
            return self

        def execute(self, **kwargs):
            assert kwargs == {"num_retries": 0}
            return result

    class Service:
        def videos(self):
            return Request()

    client._get_list_service = lambda: Service()
    state = client.get_video("vid")
    assert state.found is True
    assert state.upload_status == "processed"
    assert state.privacy_status == "private"

    result["items"] = [
        {
            "status": {
                "uploadStatus": "rejected",
                "privacyStatus": "unlisted",
                "rejectionReason": "copyright",
            }
        }
    ]
    rejected = client.get_video("vid")
    assert rejected.upload_status == "rejected"
    assert rejected.failure_reason == "copyright"

    result["items"] = []
    assert client.get_video("vid").found is False


def test_telegram_sends_plain_https_message_without_exposing_token():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True, "result": {}})

    telegram = RealTelegram("secret-bot-token", "42")
    telegram._http.close()
    telegram._http = httpx.Client(transport=httpx.MockTransport(handler))
    telegram.send("Title and link")
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert request.url.host == "api.telegram.org"
    assert request.url.path == "/botsecret-bot-token/sendMessage"
    form = urllib.parse.parse_qs(request.content.decode())
    assert form == {
        "chat_id": ["42"],
        "text": ["Title and link"],
        "disable_web_page_preview": ["true"],
    }


def test_telegram_errors_do_not_include_token_or_response_body():
    for status, kind in [(500, "transient"), (401, "permanent"), (429, "transient")]:
        def handler(request: httpx.Request, status=status) -> httpx.Response:
            if status == 429:
                return httpx.Response(
                    429, json={"ok": False, "parameters": {"retry_after": 7}}
                )
            return httpx.Response(status, text="echo secret-bot-token")

        telegram = RealTelegram("secret-bot-token", "42")
        telegram._http.close()
        telegram._http = httpx.Client(transport=httpx.MockTransport(handler))
        with pytest.raises(UpstreamError) as raised:
            telegram.send("message")
        assert raised.value.kind == kind
        assert "secret-bot-token" not in raised.value.message
        assert "api.telegram.org" not in raised.value.message
        if status == 429:
            assert raised.value.retry_after == 7
