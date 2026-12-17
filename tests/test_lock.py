from pathlib import Path

import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.lock import ProjectLock


def test_project_lock_contention(tmp_path: Path) -> None:
    first = ProjectLock(tmp_path)
    second = ProjectLock(tmp_path)
    first.acquire()
    assert first.held
    assert (tmp_path / ".godot" / "gdmcp.lock").exists()
    with pytest.raises(GdmcpError) as exc:
        second.acquire()
    assert exc.value.code is ErrorCode.DAEMON_UNAVAILABLE
    assert not second.held
    first.release()
    assert not first.held
    second.acquire()
    assert second.held
    second.release()
    assert not second.held


def test_project_lock_release_is_idempotent(tmp_path: Path) -> None:
    lock = ProjectLock(tmp_path)
    lock.release()
    lock.acquire()
    lock.release()
    lock.release()
    assert not lock.held
