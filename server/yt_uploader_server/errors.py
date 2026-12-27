from __future__ import annotations

from dataclasses import dataclass


class DomainError(Exception):
    """An error whose message is safe to return to an authenticated client."""


class ValidationError(DomainError):
    pass


class DiskSpaceError(DomainError):
    pass


class NotFoundError(DomainError):
    pass


class StorageFailure(DomainError):
    pass


class ConflictError(DomainError):
    def __init__(self, message: str, *, existing: dict | None = None):
        super().__init__(message)
        self.existing = existing


class OffsetConflict(DomainError):
    def __init__(self, offset: int, status: str):
        super().__init__("Upload offset does not match the server")
        self.offset = offset
        self.status = status


@dataclass
class UpstreamError(DomainError):
    """Failure from YouTube or Telegram.

    kind is one of: transient, quota, auth, permanent, session_expired.
    The message never contains credentials, URLs with embedded tokens, or raw
    response bodies.
    """

    kind: str
    message: str
    retry_after: float | None = None

    def __str__(self) -> str:
        return self.message
