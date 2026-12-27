from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from pathlib import Path

from .config import CHUNK_SIZE


class StorageError(RuntimeError):
    pass


def write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError("short write")
        view = view[written:]


def fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class Storage:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.videos_dir = data_dir / "videos"
        self.tmp_dir = data_dir / "tmp"
        for directory in (data_dir, self.videos_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)

    @staticmethod
    def _validate_id(upload_id: str) -> str:
        try:
            canonical = str(uuid.UUID(upload_id))
        except (ValueError, AttributeError) as exc:
            raise StorageError("Invalid upload identifier") from exc
        if canonical != upload_id:
            raise StorageError("Invalid upload identifier")
        return canonical

    def video_path(self, upload_id: str) -> Path:
        return self.videos_dir / self._validate_id(upload_id)

    def new_temp_path(self) -> Path:
        return self.tmp_dir / uuid.uuid4().hex

    def cleanup_tmp(self) -> None:
        for entry in self.tmp_dir.iterdir():
            if entry.is_file() or entry.is_symlink():
                try:
                    entry.unlink()
                except OSError:
                    pass

    def commit_chunk(self, temp_path: Path, upload_id: str, offset: int) -> int:
        """Copy a staged chunk into the video file at offset, then fsync it.

        The database offset is committed by the caller afterwards. If the caller
        crashes between this fsync and the database commit, the next chunk
        truncates back to the committed offset before writing.
        """
        target = self.video_path(upload_id)
        length = temp_path.stat().st_size
        if offset > 0 and not target.exists():
            raise StorageError("Stored upload data is missing")
        existed = target.exists()
        try:
            fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as exc:
            raise StorageError(f"Could not open upload data: {exc.strerror}") from exc
        try:
            with os.fdopen(fd, "r+b") as output:
                output.seek(0, os.SEEK_END)
                if output.tell() > offset:
                    output.truncate(offset)
                    output.seek(offset)
                if output.tell() != offset:
                    raise StorageError("Stored upload is shorter than its committed offset")
                with open(temp_path, "rb") as source:
                    shutil.copyfileobj(source, output, CHUNK_SIZE)
                output.flush()
                os.fsync(output.fileno())
        except OSError as exc:
            raise StorageError(f"Could not store upload data: {exc.strerror}") from exc
        if not existed:
            fsync_directory(self.videos_dir)
        return offset + length

    def hash_file(self, upload_id: str) -> tuple[str, int]:
        path = self.video_path(upload_id)
        digest = hashlib.sha256()
        total = 0
        with open(path, "rb") as handle:
            while True:
                block = handle.read(CHUNK_SIZE)
                if not block:
                    break
                total += len(block)
                digest.update(block)
        return digest.hexdigest(), total

    def file_size(self, upload_id: str) -> int | None:
        try:
            return self.video_path(upload_id).stat().st_size
        except FileNotFoundError:
            return None

    def delete_video(self, upload_id: str) -> None:
        try:
            self.video_path(upload_id).unlink()
        except FileNotFoundError:
            return
        fsync_directory(self.videos_dir)

    def free_bytes(self) -> int:
        return shutil.disk_usage(self.data_dir).free
