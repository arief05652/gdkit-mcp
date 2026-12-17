import os
import sys
from pathlib import Path
from threading import Lock

from .errors import ErrorCode, GdmcpError

_HELD_PATHS: set[Path] = set()
_HELD_MUTEX = Lock()

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class ProjectLock:
    """Advisory OS lock so only one daemon owns a project at a time."""

    def __init__(self, project_root: Path) -> None:
        self._project_root = project_root
        self._fd: int | None = None
        self._lock_path: Path | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            return
        lock_dir = self._project_root / ".godot"
        lock_path = (lock_dir / "gdmcp.lock").resolve(strict=False)
        with _HELD_MUTEX:
            if lock_path in _HELD_PATHS:
                raise GdmcpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    f"Another gdmcp daemon already owns project {self._project_root}",
                    hint="Close the other gdmcp server for this project and retry.",
                )
            _HELD_PATHS.add(lock_path)
        try:
            lock_dir.mkdir(parents=True, exist_ok=True)
            fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
            try:
                if os.name == "nt":
                    os.write(fd, b"0")
                _try_lock(fd)
            except OSError as exc:
                os.close(fd)
                raise GdmcpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    f"Another gdmcp daemon already owns project {self._project_root}",
                    hint="Close the other gdmcp server for this project and retry.",
                ) from exc
        except OSError as exc:
            with _HELD_MUTEX:
                _HELD_PATHS.discard(lock_path)
            raise GdmcpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                f"Cannot create project lock for {self._project_root}: {exc}",
                hint="Check project directory permissions.",
            ) from exc
        except BaseException:
            with _HELD_MUTEX:
                _HELD_PATHS.discard(lock_path)
            raise
        self._lock_path = lock_path
        self._fd = fd

    def release(self) -> None:
        fd = self._fd
        if fd is None:
            return
        self._fd = None
        lock_path = self._lock_path
        self._lock_path = None
        try:
            _unlock(fd)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        if lock_path is not None:
            with _HELD_MUTEX:
                _HELD_PATHS.discard(lock_path)
