from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Mapping

import httpx

from .config import Config
from .errors import UpstreamError
from .fakes import UploadState, VideoState

TOKEN_URI = "https://oauth2.googleapis.com/token"
UPLOAD_URI = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
VIDEO_URI = "https://www.googleapis.com/youtube/v3/videos"
YOUTUBE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]
QUOTA_REASONS = {"quotaExceeded", "dailyLimitExceeded", "uploadLimitExceeded"}
RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded"}
AUTH_REASONS = {"authError", "unauthorized", "invalidCredentials"}


def _safe_message(raw: Any, fallback: str) -> str:
    if isinstance(raw, str):
        text = re.sub(r"\s+", " ", raw).strip()
        if text:
            return text[:400]
    return fallback


def _network_error(operation: str) -> UpstreamError:
    return UpstreamError(
        "transient", f"Could not reach YouTube while trying to {operation}"
    )


class RealYouTube:
    """YouTube Data API client.

    videos.list uses google-api-python-client. The resumable upload protocol is
    implemented directly so its session URI and byte offset can be persisted
    and safely resumed after a server restart.
    """

    def __init__(self, config: Config):
        self.config = config
        self._http = httpx.Client(
            timeout=httpx.Timeout(connect=15.0, read=600.0, write=600.0, pool=15.0),
            follow_redirects=False,
            trust_env=False,
        )
        self._access_token: str | None = None
        self._expires_at = 0.0
        self._list_service = None

    def close(self) -> None:
        self._http.close()

    def _token_request(self) -> None:
        try:
            response = self._http.post(
                TOKEN_URI,
                data={
                    "client_id": self.config.youtube_client_id,
                    "client_secret": self.config.youtube_client_secret,
                    "refresh_token": self.config.youtube_refresh_token,
                    "grant_type": "refresh_token",
                },
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(
                "transient", "Could not reach Google to refresh YouTube authorization"
            ) from exc
        if response.status_code != 200:
            try:
                code = str(response.json().get("error", ""))
            except (ValueError, AttributeError):
                code = ""
            if code in {"invalid_grant", "invalid_client", "unauthorized_client"}:
                raise UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                )
            if response.status_code >= 500 or response.status_code == 429:
                raise UpstreamError(
                    "transient", "Google is temporarily unavailable while refreshing authorization"
                )
            # Do not include response bodies or token-endpoint URLs in logs/messages.
            raise UpstreamError(
                "auth",
                "Google rejected the YouTube OAuth credentials. Check the client ID, "
                "client secret, and refresh token.",
            )
        try:
            payload = response.json()
            token = payload["access_token"]
            expires_in = int(payload.get("expires_in", 3600))
        except (ValueError, KeyError, TypeError) as exc:
            raise UpstreamError(
                "transient", "Google returned an unreadable authorization response"
            ) from exc
        self._access_token = str(token)
        self._expires_at = time.time() + max(0, expires_in - 60)

    def _token(self, force: bool = False) -> str:
        if force or not self._access_token or time.time() >= self._expires_at:
            self._access_token = None
            self._token_request()
        assert self._access_token is not None
        return self._access_token

    def _authorized(
        self,
        method: str,
        url: str,
        *,
        operation: str,
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        for attempt in range(2):
            request_headers = dict(headers or {})
            request_headers["Authorization"] = f"Bearer {self._token(force=attempt > 0)}"
            try:
                response = self._http.request(
                    method, url, headers=request_headers, content=content
                )
            except httpx.HTTPError as exc:
                raise _network_error(operation) from exc
            if response.status_code == 401 and attempt == 0:
                continue
            return response
        raise UpstreamError("auth", "YouTube rejected the access token")

    @staticmethod
    def _error_details(response: httpx.Response) -> tuple[str, str]:
        try:
            payload = response.json()
            error = payload.get("error", {})
            errors = error.get("errors") or []
            reason = str(errors[0].get("reason", "")) if errors else ""
            message = _safe_message(error.get("message"), "")
            return reason, message
        except (ValueError, AttributeError, TypeError):
            return "", ""

    def _raise_response(
        self, response: httpx.Response, operation: str
    ) -> None:
        status = response.status_code
        reason, message = self._error_details(response)
        fallback = f"YouTube returned HTTP {status} while trying to {operation}"
        if status == 401 or reason in AUTH_REASONS:
            raise UpstreamError(
                "auth",
                "YouTube authorization was revoked or is invalid. "
                "Replace the YouTube credentials and retry.",
            )
        if status == 403 and reason in QUOTA_REASONS:
            raise UpstreamError("quota", "YouTube daily quota is exhausted")
        if status in {404, 410} and operation.startswith("upload"):
            raise UpstreamError(
                "session_expired",
                "The YouTube upload session expired. Retry to start a new upload "
                "after confirming no earlier upload exists.",
            )
        if status == 429 or status >= 500 or reason in RATE_REASONS:
            raise UpstreamError(
                "transient", f"YouTube is temporarily unavailable ({status}) while trying to {operation}"
            )
        raise UpstreamError("permanent", _safe_message(message, fallback))

    @staticmethod
    def _upload_state(response: httpx.Response, total: int) -> UploadState:
        if response.status_code in {200, 201}:
            try:
                video_id = str(response.json()["id"])
            except (ValueError, KeyError, TypeError) as exc:
                raise UpstreamError(
                    "transient", "YouTube returned an unreadable completed-upload response"
                ) from exc
            return UploadState(total, video_id)
        if response.status_code == 308:
            range_header = response.headers.get("Range", "")
            offset = 0
            match = re.fullmatch(r"bytes=0-(\d+)", range_header.strip())
            if match:
                offset = int(match.group(1)) + 1
            return UploadState(min(offset, total), None)
        raise UpstreamError(
            "transient", "YouTube returned an unexpected upload response"
        )

    @staticmethod
    def _job_value(job: Mapping[str, Any] | Any, key: str) -> Any:
        try:
            return job[key]
        except (KeyError, TypeError, IndexError):
            return getattr(job, key)

    def create_session(self, job: Mapping[str, Any]) -> str:
        payload = {
            "snippet": {
                "title": self._job_value(job, "title"),
                "description": self._job_value(job, "description"),
            },
            "status": {
                "privacyStatus": self._job_value(job, "privacy"),
                "selfDeclaredMadeForKids": False,
            },
        }
        response = self._authorized(
            "POST",
            UPLOAD_URI,
            operation="create an upload",
            headers={
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Length": str(self._job_value(job, "size")),
                "X-Upload-Content-Type": "application/octet-stream",
            },
            content=json.dumps(payload).encode("utf-8"),
        )
        if response.status_code != 200:
            self._raise_response(response, "create an upload")
        location = response.headers.get("Location")
        if not location:
            raise UpstreamError(
                "permanent", "YouTube did not return a resumable upload session"
            )
        return location

    def query_upload(self, session_uri: str, total: int) -> UploadState:
        response = self._authorized(
            "PUT",
            session_uri,
            operation="upload video data",
            headers={
                "Content-Length": "0",
                "Content-Range": f"bytes */{total}",
            },
            content=b"",
        )
        if response.status_code not in {200, 201, 308}:
            self._raise_response(response, "upload video data")
        return self._upload_state(response, total)

    def upload_chunk(
        self,
        session_uri: str,
        start: int,
        end: int,
        total: int,
        file_path: Path | None = None,
    ) -> UploadState:
        if file_path is None:
            raise UpstreamError("transient", "Could not read stored video data")
        try:
            with open(file_path, "rb") as handle:
                handle.seek(start)
                data = handle.read(end - start)
        except OSError as exc:
            raise UpstreamError("transient", "Could not read stored video data") from exc
        if len(data) != end - start:
            raise UpstreamError("transient", "Stored video data ended unexpectedly")
        response = self._authorized(
            "PUT",
            session_uri,
            operation="upload video data",
            headers={
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
                "Content-Range": f"bytes {start}-{end - 1}/{total}",
            },
            content=data,
        )
        if response.status_code not in {200, 201, 308}:
            self._raise_response(response, "upload video data")
        return self._upload_state(response, total)

    def _get_list_service(self):
        if self._list_service is None:
            # Imports are local so fake-service tests never need Google code.
            from google.oauth2.credentials import Credentials
            from googleapiclient.discovery import build

            credentials = Credentials(
                token=None,
                refresh_token=self.config.youtube_refresh_token,
                token_uri=TOKEN_URI,
                client_id=self.config.youtube_client_id,
                client_secret=self.config.youtube_client_secret,
                scopes=YOUTUBE_SCOPES,
            )
            self._list_service = build(
                "youtube", "v3", credentials=credentials, cache_discovery=False
            )
        return self._list_service

    def get_video(self, video_id: str) -> VideoState:
        try:
            from google.auth.exceptions import GoogleAuthError, RefreshError
            from googleapiclient.errors import HttpError
            import httplib2
        except ImportError as exc:  # pragma: no cover - packaging failure
            raise UpstreamError("permanent", "Google API libraries are not installed") from exc

        try:
            response = (
                self._get_list_service()
                .videos()
                .list(part="status", id=video_id)
                .execute(num_retries=0)
            )
        except RefreshError as exc:
            raise UpstreamError(
                "auth",
                "YouTube authorization was revoked or is invalid. "
                "Replace the YouTube credentials and retry.",
            ) from exc
        except GoogleAuthError as exc:
            raise UpstreamError(
                "transient", "Could not refresh YouTube authorization"
            ) from exc
        except httplib2.HttpLib2Error as exc:
            raise _network_error("check processing") from exc
        except OSError as exc:
            raise _network_error("check processing") from exc
        except HttpError as exc:
            status = int(getattr(exc.resp, "status", 0) or 0)
            raw = getattr(exc, "content", b"")
            reason = ""
            message = ""
            try:
                payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
                error = payload.get("error", {})
                errors = error.get("errors") or []
                reason = str(errors[0].get("reason", "")) if errors else ""
                message = _safe_message(error.get("message"), "")
            except (ValueError, AttributeError, TypeError, UnicodeDecodeError):
                pass
            if status == 401 or reason in AUTH_REASONS:
                raise UpstreamError(
                    "auth",
                    "YouTube authorization was revoked or is invalid. "
                    "Replace the YouTube credentials and retry.",
                ) from exc
            if status == 403 and reason in QUOTA_REASONS:
                raise UpstreamError(
                    "quota", "YouTube daily quota is exhausted"
                ) from exc
            if status == 429 or status >= 500 or reason in RATE_REASONS:
                raise UpstreamError(
                    "transient",
                    f"YouTube is temporarily unavailable ({status}) while checking processing",
                ) from exc
            raise UpstreamError(
                "permanent",
                message or f"YouTube returned HTTP {status} while checking processing",
            ) from exc

        items = response.get("items") or []
        if not items:
            return VideoState(False, "missing", None, "")
        status = items[0].get("status") or {}
        upload_status = str(status.get("uploadStatus", "")).lower()
        privacy = status.get("privacyStatus")
        if privacy is not None:
            privacy = str(privacy)
        reason = status.get("rejectionReason") or status.get("failureReason") or ""
        return VideoState(
            True,
            upload_status,
            privacy,
            _safe_message(reason, ""),
        )
