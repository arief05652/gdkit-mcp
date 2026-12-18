import asyncio
from pathlib import Path
from typing import cast

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.godot import GodotVersion
from gdmcp.output import OutputBuffer, StreamName
from gdmcp.process import CommandResult, ProcessManager
from gdmcp.runner import ProcessService


class FakeProcess:
    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.buffer = OutputBuffer()
        self._running = True
        self.returncode: int | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    def finish(self, code: int = 0) -> None:
        self._running = False
        self.returncode = code
        self.buffer.close()

    async def stop(self, *, grace: float = 0.0) -> int:
        del grace
        self.finish(0)
        return 0


class FakeManager:
    def __init__(self) -> None:
        self.started: list[tuple[str, list[str], Path | None]] = []
        self.envs: list[dict[str, str]] = []
        self.processes: dict[str, FakeProcess] = {}
        self.next_pid = 1000

    async def start(
        self,
        name: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: object = None,
    ) -> FakeProcess:
        process = FakeProcess(self.next_pid)
        self.next_pid += 1
        self.started.append((name, list(args), cwd))
        self.envs.append(dict(env) if isinstance(env, dict) else {})
        self.processes[name] = process
        return process

    def get(self, name: str) -> FakeProcess | None:
        return self.processes.get(name)

    async def stop_all(self, *, grace: float | None = None) -> None:
        del grace
        for process in self.processes.values():
            if process.is_running:
                await process.stop()


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    return root.resolve()


@pytest.fixture
def fake_godot(monkeypatch: pytest.MonkeyPatch) -> None:
    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.runner.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.runner.detect_godot_version", detect)


@pytest.fixture
def fake_manager() -> FakeManager:
    return FakeManager()


@pytest.fixture
def service(
    project: Path, fake_godot: None, fake_manager: FakeManager
) -> ProcessService:
    del fake_godot
    return ProcessService(
        Settings(project_path=project, kill_grace=0.1),
        cast(ProcessManager, fake_manager),
    )


async def test_launch_editor_and_run_project_track_processes(
    project: Path, fake_manager: FakeManager, service: ProcessService
) -> None:
    editor = await service.launch_editor()
    assert editor["process"] == "editor"
    assert editor["pid"] == 1000
    assert fake_manager.started[-1][1] == [
        "/fake/godot",
        "--editor",
        "--path",
        str(project),
    ]
    assert fake_manager.started[-1][2] == project

    game = await service.run_project(headless=True)
    assert game["process"] == "game"
    assert game["headless"] is True
    assert fake_manager.started[-1][1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--script",
        "res://.godot/gdmcp/game_bridge.gd",
    ]
    assert (project / ".godot" / "gdmcp" / "game_bridge.gd").is_file()
    assert fake_manager.envs[-1]["GDMCP_BRIDGE_PORT"].isdigit()
    assert fake_manager.envs[-1]["GDMCP_BRIDGE_TOKEN"]
    status = service.process_status()
    processes = status["processes"]
    assert isinstance(processes, dict)
    assert processes["editor"]["running"] is True
    assert processes["game"]["running"] is True

    stopped = await service.stop_project()
    stopped_items = stopped["stopped"]
    assert isinstance(stopped_items, list)
    assert stopped_items[0]["process"] == "game"
    assert stopped_items[0]["returncode"] == 0

    both = await service.stop_project(target="all")
    both_items = both["stopped"]
    assert isinstance(both_items, list)
    assert [item["process"] for item in both_items if isinstance(item, dict)] == [
        "game",
        "editor",
    ]

    again = await service.stop_project()
    again_items = again["stopped"]
    assert isinstance(again_items, list)
    assert again_items[0]["returncode"] == 0
    with pytest.raises(GdmcpError) as exc:
        await service.stop_project(target="invalid")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_debug_output_survives_exit_and_is_incremental(
    project: Path, fake_manager: FakeManager, service: ProcessService
) -> None:
    await service.run_project()
    process = fake_manager.processes[f"game:{project}"]
    process.buffer.append(StreamName.STDOUT, "one\ntwo\n")
    process.finish(3)

    first = await service.get_debug_output(cursor=0)
    assert first["running"] is False
    assert first["returncode"] == 3
    entries = first["entries"]
    assert isinstance(entries, list)
    assert [entry["text"] for entry in entries if isinstance(entry, dict)] == ["one", "two"]
    assert first["cursor"] == 2

    second = await service.get_debug_output(cursor=2)
    assert second["entries"] == []
    assert second["cursor"] == 2

    with pytest.raises(GdmcpError) as exc:
        await service.get_debug_output(cursor=99)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_wait_for_output_pattern_timeout_and_exit(
    project: Path, fake_manager: FakeManager, service: ProcessService
) -> None:
    await service.run_project()
    process = fake_manager.processes[f"game:{project}"]

    async def emit() -> None:
        await asyncio.sleep(0.05)
        process.buffer.append(StreamName.STDOUT, "loading\nready\n")

    task = asyncio.create_task(emit())
    matched = await service.wait_for_output(pattern="ready", timeout=1.0)
    await task
    assert matched["matched"] is True
    assert matched["timed_out"] is False
    assert matched["cursor"] == 2

    timed_out = await service.wait_for_output(cursor=2, pattern="never", timeout=0.05)
    assert timed_out["matched"] is False
    assert timed_out["timed_out"] is True

    with pytest.raises(GdmcpError) as exc:
        await service.wait_for_output(cursor=2, timeout=1000)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint == "Timeout is in seconds; use 1.5 for 1500 ms."

    process.finish(0)
    exited = await service.wait_for_output(cursor=2, pattern="never", timeout=1.0)
    assert exited["matched"] is False
    assert exited["timed_out"] is False
    assert exited["process_exited"] is True


async def test_wait_for_output_timeout_returns_latest_output_and_progress(
    project: Path, fake_manager: FakeManager, service: ProcessService
) -> None:
    await service.run_project()
    process = fake_manager.processes[f"game:{project}"]
    reports: list[tuple[float, float | None, str | None]] = []

    async def progress(
        current: float, total: float | None, message: str | None
    ) -> None:
        reports.append((current, total, message))

    async def emit() -> None:
        await asyncio.sleep(0.05)
        process.buffer.append(StreamName.STDOUT, "still working\n")

    task = asyncio.create_task(emit())
    timed_out = await service.wait_for_output(
        pattern="never",
        timeout=0.2,
        progress=progress,
    )
    await task
    assert timed_out["matched"] is False
    assert timed_out["timed_out"] is True
    entries = timed_out["entries"]
    assert isinstance(entries, list)
    assert [entry["text"] for entry in entries if isinstance(entry, dict)] == ["still working"]
    assert reports
    assert reports[-1][0] == 0.2
    assert reports[-1][1] == 0.2


async def test_run_headless_check_script_and_project(
    project: Path,
    service: ProcessService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (project / "good.gd").write_text("extends Node\n")
    (project / "bad.gd").write_text("extends Node\nfunc broken(:\n")
    (project / "bad.cs").write_text("class X {}")
    (project / "sub").mkdir()
    (project / "sub" / "other.gd").write_text("extends Node\n")
    calls: list[list[str]] = []
    returncodes: dict[str, int] = {}

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        calls.append(list(args))
        script = args[-1].removeprefix("res://")
        return CommandResult(returncodes.get(script, 0), "out", "err")

    monkeypatch.setattr("gdmcp.runner.run_command", fake_run_command)

    good = await service.run_headless_check(script_path="good.gd")
    assert good["ok"] is True
    assert good["scripts_checked"] == 1
    assert "--headless" in calls[-1]
    assert calls[-1][-3:] == ["--check-only", "--script", "res://good.gd"]

    returncodes["bad.gd"] = 1
    bad = await service.run_headless_check(script_path="bad.gd")
    assert bad["ok"] is False
    assert bad["returncode"] == 1
    assert bad["failed_script"] == "res://bad.gd"

    project_check = await service.run_headless_check()
    assert project_check["ok"] is False
    assert project_check["scripts_checked"] == 1
    assert project_check["failed_script"] == "res://bad.gd"
    assert project_check["truncated"] is False

    returncodes.clear()

    async def parse_error_with_zero_exit(
        args: list[str], **kwargs: object
    ) -> CommandResult:
        del kwargs
        if args[-1].endswith("bad.gd"):
            return CommandResult(0, "", "SCRIPT ERROR: Parse Error: Expected parameter name.")
        return CommandResult(0, "out", "err")

    monkeypatch.setattr("gdmcp.runner.run_command", parse_error_with_zero_exit)
    bad_zero = await service.run_headless_check(script_path="bad.gd")
    assert bad_zero["ok"] is False
    assert bad_zero["failed_script"] == "res://bad.gd"

    monkeypatch.setattr("gdmcp.runner.run_command", fake_run_command)
    returncodes.clear()
    reports: list[tuple[float, float | None, str | None]] = []

    async def progress(
        current: float, total: float | None, message: str | None
    ) -> None:
        reports.append((current, total, message))

    all_good = await service.run_headless_check(progress=progress)
    assert all_good["ok"] is True
    assert all_good["scripts_checked"] == 3
    assert reports[-1][0] == 3.0
    assert reports[-1][1] == 3.0

    with pytest.raises(GdmcpError) as exc:
        await service.run_headless_check(script_path="bad.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.run_headless_check(script_path="../escape.gd")
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT
    with pytest.raises(GdmcpError) as exc:
        await service.run_headless_check(timeout=0)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.run_headless_check(timeout=301)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint == "Timeout is in seconds; use 1.5 for 1500 ms."


async def test_run_project_scene_args_and_run_scene(
    project: Path, fake_manager: FakeManager, service: ProcessService
) -> None:
    (project / "level.tscn").write_text("[gd_scene format=3]\n")
    await service.run_project(
        headless=True,
        scene="level.tscn",
        quit_after=5,
        args=["--difficulty", "hard"],
    )
    assert fake_manager.started[-1][1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--quit-after",
        "5",
        "--script",
        "res://.godot/gdmcp/game_bridge.gd",
        "--",
        "--difficulty",
        "hard",
    ]

    await service.run_scene("level.tscn")
    assert fake_manager.started[-1][1] == [
        "/fake/godot",
        "--path",
        str(project),
        "--script",
        "res://.godot/gdmcp/game_bridge.gd",
    ]

    for kwargs in (
        {"scene": "level.txt"},
        {"quit_after": 0},
        {"quit_after": True},
        {"args": "not-a-list"},
        {"args": [1]},
        {"args": ["bad\x00arg"]},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.run_project(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.run_project(scene="missing.tscn")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.run_scene("")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_run_script_headless_args_and_validation(
    project: Path, service: ProcessService, monkeypatch: pytest.MonkeyPatch
) -> None:
    (project / "test.gd").write_text("extends SceneTree\n")
    calls: list[list[str]] = []

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        calls.append(list(args))
        return CommandResult(0, "script out", "script err")

    monkeypatch.setattr("gdmcp.runner.run_command", fake_run_command)
    result = await service.run_script("test.gd", args=["--fast", "1"])
    assert result["ok"] is True
    assert result["returncode"] == 0
    assert result["script_path"] == "res://test.gd"
    assert result["stdout"] == "script out"
    assert result["stderr"] == "script err"
    assert result["headless"] is True
    assert result["audio_driver"] is None
    assert calls[-1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--script",
        "res://test.gd",
        "--",
        "--fast",
        "1",
    ]
    live = await service.run_script(
        "test.gd",
        headless=False,
        audio_driver="PulseAudio",
    )
    assert live["headless"] is False
    assert live["audio_driver"] == "PulseAudio"
    assert calls[-1] == [
        "/fake/godot",
        "--path",
        str(project),
        "--script",
        "res://test.gd",
        "--audio-driver",
        "PulseAudio",
    ]
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("missing.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    (project / "bad.cs").write_text("class X {}")
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("bad.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("test.gd", timeout=0)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("test.gd", timeout=1500)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint == "Timeout is in seconds; use 1.5 for 1500 ms."
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("test.gd", headless="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.run_script("test.gd", audio_driver=" ")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_send_input_and_screenshot_validation(
    project: Path, service: ProcessService
) -> None:
    for events in (
        [],
        "not-a-list",
        [{"type": "unknown"}],
        [{"type": "action", "action": ""}],
        [{"type": "action", "action": "jump", "pressed": "yes"}],
        [{"type": "action", "action": "jump", "strength": 2}],
        [{"type": "key", "key": ""}],
        [{"type": "mouse_motion", "position": [1]}],
        [{"type": "mouse_button", "position": [1, 2], "button": 0}],
        [{"type": "mouse_button", "position": [1, 2], "button": "side"}],
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.send_input(events)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    with pytest.raises(GdmcpError) as exc:
        await service.send_input([{"type": "key", "keycode": "Right", "pressed": True}])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint is not None and "not 'keycode'" in exc.value.hint

    for path in ("shot.jpg", "../escape.png", ".godot/shot.png", ""):
        with pytest.raises(GdmcpError) as exc:
            await service.take_screenshot(path=path)
        assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.OUTSIDE_PROJECT)

    with pytest.raises(GdmcpError) as exc:
        await service.send_input([{"type": "action", "action": "jump"}])
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.take_screenshot()
    assert exc.value.code is ErrorCode.NOT_FOUND


async def test_runtime_bridge_tool_validation_and_condition_polling(
    project: Path, service: ProcessService, monkeypatch: pytest.MonkeyPatch
) -> None:
    for kwargs in (
        {"include_properties": "yes"},
        {"max_depth": 0},
        {"max_depth": 129},
        {"properties": "name"},
        {"properties": [""]},
        {"node_path": ""},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.get_game_tree(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for kwargs in (
        {"visible_only": "yes"},
        {"max_results": 0},
        {"max_results": 5001},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.get_ui_elements(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for expression in ("", "x\x00y", "a" * 4001):
        with pytest.raises(GdmcpError) as exc:
            await service.eval_game(expression)
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for args in ("not-a-list", [object()]):
        with pytest.raises(GdmcpError) as exc:
            await service.eval_game("state", args=args)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for kwargs in (
        {"timeout": 0},
        {"timeout": 1500},
        {"interval": 0},
        {"interval": "fast"},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.wait_for_condition("true", **kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.get_game_state()
    assert exc.value.code is ErrorCode.NOT_FOUND

    calls: list[tuple[str, dict[str, object]]] = []
    responses: list[dict[str, object]] = [
        {"value": 0, "truthy": False},
        {"value": 1, "truthy": True},
    ]

    async def fake_bridge(
        self: object,
        root: Path,
        method: str,
        params: dict[str, object],
        *,
        timeout: float | None = None,
    ) -> dict[str, object]:
        del self, root, timeout
        calls.append((method, dict(params)))
        return responses[min(len(calls) - 1, len(responses) - 1)]

    monkeypatch.setattr("gdmcp.runner.ProcessService._bridge_request", fake_bridge)
    result = await service.wait_for_condition("state == 1", timeout=1.0, interval=0.01)
    assert result["matched"] is True
    assert result["timed_out"] is False
    assert result["attempts"] == 2
    assert result["value"] == 1
    assert calls[0] == (
        "eval",
        {"expression": "state == 1", "node_path": ".", "args": []},
    )

    responses[:] = [{"value": 0, "truthy": False}]
    timed_out = await service.wait_for_condition("state == 1", timeout=0.05, interval=0.01)
    assert timed_out["matched"] is False
    assert timed_out["timed_out"] is True
    assert timed_out["attempts"] >= 1


async def test_bridge_request_input_screenshot_and_error(
    project: Path,
    fake_manager: FakeManager,
    service: ProcessService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    received: list[dict[str, object]] = []

    async def handle(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        import json

        raw = await reader.readline()
        request = json.loads(raw)
        received.append(request)
        method = request["method"]
        if request["token"] != "bridge-token":
            response: dict[str, object] = {
                "id": request["id"],
                "ok": False,
                "error": {"code": "unauthorized", "message": "Authentication failed"},
            }
        elif method == "input":
            response = {
                "id": request["id"],
                "ok": True,
                "result": {"sent": len(request["params"]["events"])},
            }
        elif method == "screenshot":
            response = {
                "id": request["id"],
                "ok": True,
                "result": {
                    "path": request["params"]["path"],
                    "width": 320,
                    "height": 180,
                    "bytes": 42,
                },
            }
        else:
            response = {
                "id": request["id"],
                "ok": False,
                "error": {"code": "invalid_argument", "message": "Unknown method"},
            }
        writer.write((json.dumps(response) + "\n").encode())
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setattr("gdmcp.runner._free_port", lambda: port)
    monkeypatch.setattr("gdmcp.runner.secrets.token_urlsafe", lambda _n: "bridge-token")
    try:
        await service.run_project(headless=True)
        sent = await service.send_input(
            [
                {"type": "action", "action": "jump", "pressed": True},
                {"type": "mouse_button", "position": [1, 2], "button": "left"},
            ]
        )
        assert sent == {"sent": 2, "process": "game"}
        assert received[-1]["params"]["events"][0] == {
            "type": "action",
            "action": "jump",
            "pressed": True,
        }
        screenshot = await service.take_screenshot(path="screenshots/game.png")
        assert screenshot == {
            "path": "res://screenshots/game.png",
            "absolute_path": str(project / "screenshots" / "game.png"),
            "width": 320,
            "height": 180,
            "bytes": 42,
        }
        assert received[-1]["method"] == "screenshot"
    finally:
        server.close()
        await server.wait_closed()
