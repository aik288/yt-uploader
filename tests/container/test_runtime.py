from __future__ import annotations

import errno
import os
import pwd
import tempfile
from pathlib import Path

import pytest

IN_CONTAINER = os.environ.get("YT_UPLOADER_IN_CONTAINER") == "1"
EXPECT_HARDENED = os.environ.get("YT_UPLOADER_EXPECT_HARDENED") == "1"

pytestmark = pytest.mark.skipif(
    not IN_CONTAINER, reason="container runtime checks only run inside the image"
)


def _proc_status() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key] = value.strip()
    return values


def _mountinfo() -> dict[str, dict[str, set[str]]]:
    mounts: dict[str, dict[str, set[str]]] = {}
    for line in Path("/proc/self/mountinfo").read_text(encoding="utf-8").splitlines():
        before, sep, _after = line.partition(" - ")
        if not sep:
            continue
        fields = before.split()
        mount_point = fields[4]
        mounts[mount_point] = {
            "options": set(fields[5].split(",")),
            "fs": set(),
        }
    return mounts


def test_runtime_user_is_uid_and_gid_10001():
    assert os.geteuid() == 10001
    assert os.getegid() == 10001
    entry = pwd.getpwuid(10001)
    assert entry.pw_name == "yt"
    assert entry.pw_uid == 10001
    assert entry.pw_gid == 10001
    assert 0 not in os.getgroups()


def test_application_code_is_root_owned_and_not_writable_by_runtime_user():
    app = Path("/app")
    assert app.stat().st_uid == 0
    assert not os.access(app, os.W_OK)
    for path in ("/app/yt_uploader_server", "/etc"):
        assert not os.access(path, os.W_OK)
    for probe in ("/app/yt-uploader-probe", "/etc/yt-uploader-probe"):
        with pytest.raises(OSError) as excinfo:
            with open(probe, "w", encoding="utf-8"):
                pass
        assert excinfo.value.errno in {errno.EACCES, errno.EROFS}


def test_tmp_is_writable_for_runtime_processes():
    with tempfile.NamedTemporaryFile(dir="/tmp", prefix="yt-probe-") as handle:
        handle.write(b"ok")
        handle.flush()
        assert Path(handle.name).read_bytes() == b"ok"


def test_hardened_runtime_drops_capabilities_and_disables_new_privileges():
    if not EXPECT_HARDENED:
        pytest.skip("set YT_UPLOADER_EXPECT_HARDENED=1 for the hardened run")
    status = _proc_status()
    assert status["NoNewPrivs"] == "1"
    assert int(status["CapInh"], 16) == 0
    assert int(status["CapPrm"], 16) == 0
    assert int(status["CapEff"], 16) == 0
    assert int(status["CapBnd"], 16) == 0


def test_hardened_runtime_has_read_only_root_and_tmp_mount():
    if not EXPECT_HARDENED:
        pytest.skip("set YT_UPLOADER_EXPECT_HARDENED=1 for the hardened run")
    mounts = _mountinfo()
    assert "ro" in mounts["/"]["options"]
    tmp = mounts["/tmp"]["options"]
    assert "rw" in tmp
    assert "nosuid" in tmp
    assert "nodev" in tmp
    # Attempting to modify anything on the root filesystem fails even where
    # world-writable directories would normally exist.
    for path in ("/usr", "/var", "/etc"):
        with pytest.raises(OSError):
            fd, temp = tempfile.mkstemp(dir=path)
            os.close(fd)
            os.unlink(temp)


def test_pid_one_runs_as_unprivileged_user():
    if not EXPECT_HARDENED:
        pytest.skip("set YT_UPLOADER_EXPECT_HARDENED=1 for the hardened run")
    status = _proc_status_for(1)
    uids = status["Uid"].split()
    gids = status["Gid"].split()
    assert all(value == "10001" for value in uids)
    assert all(value == "10001" for value in gids)


def _proc_status_for(pid: int) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            values[key] = value.strip()
    return values
