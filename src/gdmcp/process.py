import asyncio
import codecs
import logging
import math
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from ._winjob import WindowsJob
from .errors import ErrorCode, GdmcpError
from .output import OutputBuffer, OutputPage, StreamName

DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_MAX_OUTPUT_LINES = 2000
DEFAULT_KILL_GRACE = 2.0
KILL_WAIT_SECONDS = 5.0
READ_CHUNK_BYTES = 4096
logger = logging.getLogger(__name__)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
_SIGKILL: int | None = cast(int | None, getattr(signal, "SIGKILL", None))


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _stream_text(page: OutputPage, stream: StreamName) -> str:
    return "\n".join(entry.text for entry in page.entries if entry.stream == stream)


async def _pump(stream: asyncio.StreamReader, name: StreamName, buffer: OutputBuffer) -> None:
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    while True:
        data = await stream.read(READ_CHUNK_BYTES)
        if not data:
            break
        text = decoder.decode(data)
        if text:
            buffer.append(name, text)
    tail = decoder.decode(b"", final=True)
    if tail:
        buffer.append(name, tail)


async def _wait_event(event: asyncio.Event, timeout: float) -> bool:
    if timeout <= 0:
        return event.is_set()
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        return False
    return True


def _signal_process_group(proc: asyncio.subprocess.Process, sig: int) -> None:
    # Signal the whole group even after the leader exits: children may still hold pipes open.
    killpg = cast(Callable[[int, int], None] | None, getattr(os, "killpg", None))
    if killpg is None:
        raise GdmcpError(
            ErrorCode.PROCESS_ERROR,
            "Process groups are not supported on this platform",
            hint="Use Windows process jobs or stop the process directly.",
        )
    try:
        killpg(proc.pid, sig)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise GdmcpError(
            ErrorCode.PROCESS_ERROR,
            f"Failed to signal process group {proc.pid}: {exc}",
            hint="Check process permissions and try again.",
        ) from exc


async def _taskkill_tree(pid: int) -> None:
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(pid),
            "/T",
            "/F",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError:
        return
    try:
        await asyncio.wait_for(killer.wait(), KILL_WAIT_SECONDS)
    except TimeoutError:
        try:
            killer.kill()
        except ProcessLookupError:
            pass


class ManagedProcess:
    def __init__(self, proc: asyncio.subprocess.Process, buffer: OutputBuffer) -> None:
        self._proc = proc
        self.buffer = buffer
        self._readers: list[asyncio.Task[None]] = []
        self._done = asyncio.Event()
        self._returncode: int | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._job: WindowsJob | None = None

    @classmethod
    async def start(
        cls,
        args: Sequence[str],
        *,
        buffer: OutputBuffer,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> "ManagedProcess":
        if not args:
            raise _invalid("Process arguments must not be empty")
        command = [str(arg) for arg in args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=cwd,
                env=dict(env) if env is not None else None,
                start_new_session=os.name == "posix",
                creationflags=_CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
            )
        except (OSError, ValueError) as exc:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Failed to start process {command[0]!r}: {exc}",
                hint="Check that the executable exists and is runnable.",
            ) from exc
        if proc.stdout is None or proc.stderr is None:
            proc.kill()
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                "Process pipes were not created",
                hint="Report this as a bug.",
            )
        logger.debug("started process %s pid=%s", command[0], proc.pid)
        instance = cls(proc, buffer)
        if os.name == "nt":
            instance._job = WindowsJob(proc.pid)
        instance._readers = [
            asyncio.create_task(_pump(proc.stdout, StreamName.STDOUT, buffer)),
            asyncio.create_task(_pump(proc.stderr, StreamName.STDERR, buffer)),
        ]
        instance._watch_task = asyncio.create_task(instance._watch())
        return instance

    async def _watch(self) -> None:
        try:
            returncode = await self._proc.wait()
            await asyncio.gather(*self._readers, return_exceptions=True)
            self._returncode = returncode
        finally:
            if self._job is not None:
                self._job.close()
            self.buffer.close()
            self._done.set()

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        return self._returncode

    @property
    def is_running(self) -> bool:
        return not self._done.is_set()

    async def wait(self, timeout: float | None = None) -> int:
        if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
            raise _invalid(f"timeout must be finite and greater than 0, got {timeout!r}")
        if timeout is None:
            await self._done.wait()
        elif not await _wait_event(self._done, timeout):
            raise GdmcpError(
                ErrorCode.TIMEOUT,
                f"Process {self.pid} did not exit within {timeout}s",
                hint="Increase the timeout or stop the process.",
            )
        if self._returncode is None:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Process {self.pid} exited without a return code",
                hint="Report this as a bug.",
            )
        return self._returncode

    async def stop(self, *, grace: float = DEFAULT_KILL_GRACE) -> int:
        if not math.isfinite(grace) or grace < 0:
            raise _invalid(f"grace must be finite and at least 0, got {grace!r}")
        if self._done.is_set():
            return await self.wait()
        logger.debug("stopping process %s", self.pid)

        if os.name == "posix":
            sigkill = _SIGKILL
            if sigkill is None:
                raise GdmcpError(
                    ErrorCode.PROCESS_ERROR,
                    "SIGKILL is not available on this platform",
                    hint="Report this as a bug.",
                )
            for sig, wait_time in (
                (signal.SIGINT, grace),
                (signal.SIGTERM, grace),
                (sigkill, None),
            ):
                if self._done.is_set():
                    break
                _signal_process_group(self._proc, sig)
                if wait_time is None:
                    break
                await _wait_event(self._done, wait_time)
            if not await _wait_event(self._done, KILL_WAIT_SECONDS):
                raise GdmcpError(
                    ErrorCode.PROCESS_ERROR,
                    f"Process {self.pid} did not exit after SIGKILL",
                    hint="The process may be stuck in an uninterruptible state.",
                )
        else:
            ctrl_break = getattr(signal, "CTRL_BREAK_EVENT", None)
            if ctrl_break is not None:
                try:
                    self._proc.send_signal(ctrl_break)
                except (ProcessLookupError, OSError, ValueError):
                    pass
            if not await _wait_event(self._done, grace):
                if self._job is not None and self._job.active:
                    self._job.terminate()
                else:
                    await _taskkill_tree(self.pid)
                    if self._proc.returncode is None:
                        try:
                            self._proc.kill()
                        except ProcessLookupError:
                            pass
                if not await _wait_event(self._done, KILL_WAIT_SECONDS):
                    raise GdmcpError(
                        ErrorCode.PROCESS_ERROR,
                        f"Process {self.pid} did not exit after kill",
                        hint="The process may be stuck in an uninterruptible state.",
                    )
        return await self.wait()


async def run_command(
    args: Sequence[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
    max_output_lines: int = DEFAULT_MAX_OUTPUT_LINES,
    grace: float = DEFAULT_KILL_GRACE,
) -> CommandResult:
    if not math.isfinite(timeout) or timeout <= 0:
        raise _invalid(f"timeout must be finite and greater than 0, got {timeout!r}")
    buffer = OutputBuffer(max_bytes=max_output_bytes, max_lines=max_output_lines)
    proc = await ManagedProcess.start(args, buffer=buffer, cwd=cwd, env=env)
    try:
        returncode = await proc.wait(timeout)
    except GdmcpError as exc:
        if exc.code is not ErrorCode.TIMEOUT:
            await proc.stop(grace=grace)
            raise
        try:
            await proc.stop(grace=grace)
        except GdmcpError as stop_exc:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Command timed out and could not be stopped: {exc.message}",
                hint=stop_exc.hint,
            ) from stop_exc
        raise GdmcpError(
            ErrorCode.TIMEOUT,
            f"Command timed out after {timeout}s: {args[0]}",
            hint="Increase the timeout or check the command for hangs.",
        ) from exc
    except BaseException:
        await proc.stop(grace=grace)
        raise
    page = buffer.read(0)
    return CommandResult(
        returncode=returncode,
        stdout=_stream_text(page, StreamName.STDOUT),
        stderr=_stream_text(page, StreamName.STDERR),
    )


class ProcessManager:
    def __init__(
        self,
        *,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        max_output_lines: int = DEFAULT_MAX_OUTPUT_LINES,
        grace: float = DEFAULT_KILL_GRACE,
    ) -> None:
        if not math.isfinite(grace) or grace < 0:
            raise _invalid(f"grace must be finite and at least 0, got {grace!r}")
        self._max_output_bytes = max_output_bytes
        self._max_output_lines = max_output_lines
        self._grace = grace
        self._processes: dict[str, ManagedProcess] = {}

    async def start(
        self,
        name: str,
        args: Sequence[str],
        *,
        cwd: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ManagedProcess:
        if not name:
            raise _invalid("Process name must not be empty")
        existing = self._processes.get(name)
        if existing is not None and existing.is_running:
            await existing.stop(grace=self._grace)
        buffer = OutputBuffer(
            max_bytes=self._max_output_bytes,
            max_lines=self._max_output_lines,
        )
        proc = await ManagedProcess.start(args, buffer=buffer, cwd=cwd, env=env)
        self._processes[name] = proc
        return proc

    def get(self, name: str) -> ManagedProcess | None:
        return self._processes.get(name)

    def require(self, name: str) -> ManagedProcess:
        proc = self._processes.get(name)
        if proc is None:
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"No process named {name!r}",
                hint="Start the process first.",
            )
        return proc

    async def stop(self, name: str, *, grace: float | None = None) -> int:
        proc = self.require(name)
        return await proc.stop(grace=self._grace if grace is None else grace)

    async def stop_all(self, *, grace: float | None = None) -> None:
        wait_grace = self._grace if grace is None else grace
        items = list(self._processes.values())
        results = await asyncio.gather(
            *(proc.stop(grace=wait_grace) for proc in items),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
