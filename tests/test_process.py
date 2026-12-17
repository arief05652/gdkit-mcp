import asyncio
import os
import signal
import sys
import time
from pathlib import Path

import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.output import OutputBuffer
from gdmcp.process import ManagedProcess, ProcessManager, run_command


def python(*code: str) -> list[str]:
    return [sys.executable, "-u", "-c", *code]


async def wait_for_text(buffer: OutputBuffer, text: str, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page = buffer.read(0)
        if any(text in entry.text for entry in page.entries):
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"Timed out waiting for {text!r} in process output")


async def test_run_command_captures_stdout_and_stderr() -> None:
    result = await run_command(
        python("import sys; print('hello'); print('oops', file=sys.stderr)"),
        timeout=5,
    )
    assert result.returncode == 0
    assert result.stdout == "hello"
    assert result.stderr == "oops"


async def test_run_command_returns_nonzero_exit_code() -> None:
    result = await run_command(python("raise SystemExit(3)"), timeout=5)
    assert result.returncode == 3


async def test_run_command_missing_executable() -> None:
    with pytest.raises(GdmcpError) as exc:
        await run_command(["/definitely/not/a/real/binary"], timeout=1)
    assert exc.value.code is ErrorCode.PROCESS_ERROR


async def test_run_command_timeout_kills_process() -> None:
    started = time.monotonic()
    with pytest.raises(GdmcpError) as exc:
        await run_command(
            python("import time; time.sleep(30)"),
            timeout=0.1,
            grace=0.05,
        )
    assert exc.value.code is ErrorCode.TIMEOUT
    assert time.monotonic() - started < 3


async def test_wait_timeout_keeps_process_alive() -> None:
    buffer = OutputBuffer()
    proc = await ManagedProcess.start(python("import time; time.sleep(30)"), buffer=buffer)
    try:
        with pytest.raises(GdmcpError) as exc:
            await proc.wait(timeout=0.05)
        assert exc.value.code is ErrorCode.TIMEOUT
        assert proc.is_running
    finally:
        await proc.stop(grace=0.05)
    assert not proc.is_running


async def test_output_survives_process_exit() -> None:
    buffer = OutputBuffer()
    proc = await ManagedProcess.start(python("print('before exit')"), buffer=buffer)
    assert await proc.wait(timeout=5) == 0
    assert not proc.is_running
    assert proc.returncode == 0
    page = buffer.read(0)
    assert [entry.text for entry in page.entries] == ["before exit"]
    assert buffer.closed


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal escalation")
async def test_stop_escalates_to_sigkill() -> None:
    script = (
        "import signal, time; "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); "
        "time.sleep(30)"
    )
    buffer = OutputBuffer()
    proc = await ManagedProcess.start(python(script), buffer=buffer)
    await wait_for_text(buffer, "ready")
    started = time.monotonic()
    returncode = await proc.stop(grace=0.05)
    assert returncode == -signal.SIGKILL
    assert time.monotonic() - started < 3
    assert not proc.is_running


@pytest.mark.skipif(os.name != "posix", reason="POSIX process groups")
async def test_stop_kills_children_holding_pipes(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "child.pid"
    child_code = (
        "import signal, time; "
        "signal.signal(signal.SIGINT, signal.SIG_IGN); "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "time.sleep(30)"
    )
    parent_code = (
        "import pathlib, subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', {child_code!r}]); "
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid)); "
        "time.sleep(30)"
    )
    buffer = OutputBuffer()
    proc = await ManagedProcess.start(python(parent_code), buffer=buffer)
    deadline = time.monotonic() + 3
    while not child_pid_file.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text())
    try:
        await proc.stop(grace=0.05)
        deadline = time.monotonic() + 3
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            stat_path = Path(f"/proc/{child_pid}/stat")
            try:
                stat_text = stat_path.read_text()
            except (FileNotFoundError, ProcessLookupError):
                alive = False
                break
            if stat_text.split()[2] == "Z":
                alive = False
                break
            await asyncio.sleep(0.01)
        assert not alive
    finally:
        if proc.is_running:
            await proc.stop(grace=0.05)


async def test_process_manager_replaces_and_stops_all() -> None:
    manager = ProcessManager(grace=0.05)
    first = await manager.start("game", python("import time; time.sleep(30)"))
    second = await manager.start("game", python("print('second')"))
    assert first is not second
    assert not first.is_running
    assert await second.wait(timeout=5) == 0
    assert manager.get("game") is second
    assert manager.require("game") is second
    with pytest.raises(GdmcpError) as exc:
        manager.require("missing")
    assert exc.value.code is ErrorCode.NOT_FOUND
    third = await manager.start("other", python("import time; time.sleep(30)"))
    await manager.stop_all(grace=0.05)
    assert not third.is_running
