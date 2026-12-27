from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictInt

from .clock import SystemClock
from .config import CHUNK_SIZE, Config
from .db import Database
from .errors import (
    ConflictError,
    DiskSpaceError,
    DomainError,
    NotFoundError,
    OffsetConflict,
    StorageFailure,
    ValidationError,
)
from .fakes import (
    FakeControl,
    FakeTelegram,
    FakeYouTube,
    PersistentFakeClock,
)
from .service import UploadService
from .storage import Storage, write_all
from .telegram import RealTelegram
from .worker import Worker
from .youtube import RealYouTube

logger = logging.getLogger("yt_uploader.api")


class CreateUploadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filename: str
    size: StrictInt
    sha256: str
    title: str
    description: str = ""
    privacy: str


class _BodyTooLarge(Exception):
    pass


def _domain_http(exc: DomainError) -> HTTPException:
    if isinstance(exc, ValidationError):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, DiskSpaceError):
        return HTTPException(status_code=507, detail=str(exc))
    if isinstance(exc, NotFoundError):
        return HTTPException(status_code=404, detail=str(exc))
    if isinstance(exc, OffsetConflict):
        return HTTPException(
            status_code=409,
            detail={
                "message": str(exc),
                "offset": exc.offset,
                "status": exc.status,
            },
        )
    if isinstance(exc, ConflictError):
        detail: dict[str, Any] = {"message": str(exc)}
        if exc.existing is not None:
            detail["existing"] = exc.existing
        return HTTPException(status_code=409, detail=detail)
    if isinstance(exc, StorageFailure):
        return HTTPException(status_code=500, detail=str(exc))
    return HTTPException(status_code=400, detail=str(exc))


def create_app(config: Config | None = None) -> FastAPI:
    if config is None:
        config = Config.from_env()
    db = Database(config.db_path)
    storage = Storage(config.data_dir)

    fake_control: FakeControl | None = None
    if config.fake_services:
        fake_clock = PersistentFakeClock(db, config.fake_start_epoch)
        clock = fake_clock
        youtube = FakeYouTube(db, fake_clock)
        telegram = FakeTelegram(db, fake_clock)
        fake_control = FakeControl(db, fake_clock)
    else:
        clock = SystemClock()
        youtube = RealYouTube(config)
        telegram = RealTelegram(config.telegram_bot_token, config.telegram_chat_id)

    service = UploadService(config, db, storage, clock)
    worker = Worker(
        config,
        service,
        youtube,
        telegram,
        clock,
        fake_clock=config.fake_services,
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        storage.cleanup_tmp()
        if config.fake_services:
            logger.warning(
                "FAKE_SERVICES=true: using local YouTube and Telegram fakes; "
                "no real uploads or messages will be sent"
            )
        service.startup_recover(clock.now())
        worker.start()
        try:
            yield
        finally:
            worker.stop()
            worker.join(timeout=15)
            for client in (youtube, telegram):
                close = getattr(client, "close", None)
                if close is not None:
                    close()
            db.close()

    app = FastAPI(
        title="yt-uploader",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.config = config
    app.state.db = db
    app.state.storage = storage
    app.state.service = service
    app.state.worker = worker
    app.state.clock = clock
    app.state.fake_control = fake_control

    @app.middleware("http")
    async def require_secret(request: Request, call_next):
        client_ip = request.client.host if request.client is not None else "unknown"
        status, retry_after = service.authenticate(
            request.headers.get("authorization"), client_ip
        )
        if status == "blocked":
            return JSONResponse(
                {"detail": "Too many failed authentication attempts"},
                status_code=429,
                headers={"Retry-After": str(retry_after)},
            )
        if status != "ok":
            return JSONResponse(
                {"detail": "Unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
        return await call_next(request)

    @app.get("/auth/check", status_code=204)
    def auth_check() -> Response:
        return Response(status_code=204)

    @app.get("/healthz")
    def healthz() -> dict[str, bool]:
        if not worker.is_alive():
            raise HTTPException(status_code=503, detail="Worker is not running")
        return {"ok": True}

    @app.post("/uploads")
    def create_upload(body: CreateUploadIn) -> JSONResponse:
        try:
            payload, created = service.create_upload(body.model_dump())
        except DomainError as exc:
            raise _domain_http(exc) from exc
        worker.wake()
        return JSONResponse(
            status_code=201 if created else 200, content=payload
        )

    @app.get("/uploads")
    def list_uploads(
        limit: int = Query(default=20, ge=1, le=100),
    ) -> list[dict[str, Any]]:
        return service.list_uploads(limit)

    @app.get("/uploads/{upload_id}")
    def get_upload(upload_id: str) -> dict[str, Any]:
        payload = service.get_upload(upload_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="Upload not found")
        return payload

    @app.patch("/uploads/{upload_id}")
    async def patch_upload(
        upload_id: str,
        request: Request,
        offset: int = Query(ge=0),
    ) -> dict[str, Any]:
        raw_length = request.headers.get("content-length")
        if raw_length is None:
            raise HTTPException(status_code=411, detail="Content-Length is required")
        try:
            content_length = int(raw_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length") from exc
        if content_length <= 0:
            raise HTTPException(status_code=400, detail="Chunk must not be empty")
        if content_length > CHUNK_SIZE:
            raise HTTPException(status_code=413, detail="Chunk is larger than 8 MiB")

        temp_path = storage.new_temp_path()
        fd = os.open(temp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            total = 0
            async for piece in request.stream():
                if not piece:
                    continue
                total += len(piece)
                if total > content_length or total > CHUNK_SIZE:
                    raise _BodyTooLarge()
                await anyio.to_thread.run_sync(write_all, fd, piece)
            await anyio.to_thread.run_sync(os.fsync, fd)
            os.close(fd)
            fd = -1
            if total != content_length:
                raise HTTPException(
                    status_code=400, detail="Body length did not match Content-Length"
                )
            try:
                result = await anyio.to_thread.run_sync(
                    service.commit_chunk, upload_id, offset, temp_path, total
                )
            finally:
                # A conflicting chunk (for example a retry after a lost
                # response) still holds the job lock briefly; wake the worker
                # even when commit_chunk raises so due work is never stranded.
                worker.wake()
            return result
        except _BodyTooLarge as exc:
            raise HTTPException(status_code=413, detail="Chunk is larger than 8 MiB") from exc
        except DomainError as exc:
            raise _domain_http(exc) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=507, detail="The server could not store the chunk"
            ) from exc
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            try:
                temp_path.unlink()
            except FileNotFoundError:
                pass

    @app.post("/uploads/{upload_id}/retry")
    async def retry_upload(upload_id: str) -> dict[str, Any]:
        try:
            payload = await anyio.to_thread.run_sync(service.retry_upload, upload_id)
        except DomainError as exc:
            raise _domain_http(exc) from exc
        worker.wake()
        return payload

    @app.post("/uploads/{upload_id}/cancel")
    async def cancel_upload(upload_id: str) -> dict[str, Any]:
        try:
            payload = await anyio.to_thread.run_sync(service.cancel_upload, upload_id)
        except DomainError as exc:
            raise _domain_http(exc) from exc
        worker.wake()
        return payload

    if fake_control is not None:

        @app.get("/fake/state")
        def fake_state() -> dict[str, Any]:
            return fake_control.state()

        @app.post("/fake/config")
        async def fake_config(request: Request) -> dict[str, bool]:
            try:
                payload = await request.json()
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid JSON") from exc
            if not isinstance(payload, dict):
                raise HTTPException(status_code=422, detail="Expected an object")
            try:
                fake_control.set(payload)
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            worker.wake()
            return {"ok": True}

        @app.post("/fake/advance")
        async def fake_advance(request: Request) -> dict[str, float]:
            try:
                payload = await request.json()
                seconds = float(payload["seconds"])
            except (ValueError, KeyError, TypeError) as exc:
                raise HTTPException(
                    status_code=422, detail="Expected {\"seconds\": number}"
                ) from exc
            if seconds < 0 or seconds != seconds or seconds == float("inf"):
                raise HTTPException(status_code=422, detail="Invalid advance")
            now = fake_control.advance(seconds)
            worker.wake()
            return {"now": now}

        @app.post("/fake/reset")
        def fake_reset() -> dict[str, bool]:
            fake_control.reset()
            worker.wake()
            return {"ok": True}

    return app
