import asyncio
import os
import signal
import sys
from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session

from gdmcp.config import Settings
from gdmcp.godot import GodotVersion
from gdmcp.json_types import JsonObject
from gdmcp.output import OutputBuffer, StreamName
from gdmcp.process import CommandResult
from gdmcp.server import create_server


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, JsonObject]] = []
        self.closed = False

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        self.calls.append((method, params or {}))
        if method == "get_scene_tree":
            return {
                "scene_path": "res://main.tscn",
                "dirty": False,
                "root": {"name": "Main", "type": "Node", "path": ".", "children": []},
            }
        return {"method": method}

    async def status(self, project_root: Path) -> JsonObject:
        return {"running": False, "project_path": str(project_root)}

    async def statuses(self) -> list[JsonObject]:
        return []

    async def close(self) -> None:
        self.closed = True


async def test_server_registers_phase_three_tools(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = FakeBackend()
    server = create_server(Settings(project_path=project), backend)
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == {
        "godot_status",
        "get_godot_version",
        "list_projects",
        "get_project_info",
        "launch_editor",
        "run_project",
        "run_scene",
        "run_script",
        "stop_project",
        "get_debug_output",
        "wait_for_output",
        "read_file",
        "write_file",
        "edit_file",
        "search_project",
        "list_resources",
        "run_headless_check",
        "get_uid",
        "update_project_uids",
        "get_scene_tree",
        "create_scene",
        "open_scene",
        "reload_scene",
        "add_node",
        "set_node_property",
        "remove_node",
        "attach_script",
        "create_resource",
        "edit_resource",
        "save_scene",
        "save_scene_as",
    }


async def test_server_maps_errors_to_tool_errors(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = FakeBackend()
    server = create_server(Settings(project_path=project), backend)
    with pytest.raises(ToolError) as exc:
        await server.call_tool("open_scene", {"path": "/etc/passwd"})
    assert "outside_project" in str(exc.value)
    with pytest.raises(ToolError) as exc:
        await server.call_tool("read_file", {"path": "/etc/passwd"})
    assert "outside_project" in str(exc.value)
    result = await server.call_tool("get_scene_tree", {})
    assert result


async def test_godot_status_and_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").write_text("config_version=5\n")

    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.server.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.server.detect_godot_version", detect)
    server = create_server(Settings(project_path=project), FakeBackend())

    async with create_connected_server_and_client_session(server) as session:
        version_result = await session.call_tool("get_godot_version", {})
        assert version_result.isError is False
        assert version_result.structuredContent is not None
        assert version_result.structuredContent["major"] == 4

        status_result = await session.call_tool("godot_status", {})
        assert status_result.isError is False
        status = status_result.structuredContent
        assert status is not None
        assert status["godot"]["available"] is True
        assert status["project_path"] == str(project)
        assert status["project_error"] is None
        assert status["daemon"] is not None
        assert status["daemons"] == []
        assert status["processes"] is not None


async def test_server_annotations_schemas_version_and_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").write_text("config_version=5\n")

    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.runner.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.runner.detect_godot_version", detect)
    server = create_server(Settings(project_path=project), FakeBackend())
    assert server._mcp_server.version == "0.1.0"

    tools = await server.list_tools()
    assert len(tools) == 31
    for tool in tools:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is not None
        assert tool.annotations.destructiveHint is not None
        assert tool.annotations.idempotentHint is not None
        assert tool.annotations.openWorldHint is not None
        assert tool.outputSchema is not None
        properties = tool.outputSchema.get("properties")
        assert isinstance(properties, dict)
        assert "result" not in properties

    progress_events: list[tuple[float, float | None, str | None]] = []

    async def on_progress(
        progress: float, total: float | None, message: str | None
    ) -> None:
        progress_events.append((progress, total, message))

    async with create_connected_server_and_client_session(server) as session:
        result = await session.call_tool(
            "run_headless_check",
            {},
            progress_callback=on_progress,
        )
    assert result.isError is False
    structured = result.structuredContent
    assert structured is not None
    assert structured["ok"] is True
    assert structured["scripts_checked"] == 0
    assert structured["truncated"] is False
    assert progress_events == [(1.0, 1.0, "No GDScript files to check")]



class ContractProcess:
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


class ContractManager:
    def __init__(self) -> None:
        self.processes: dict[str, ContractProcess] = {}
        self.next_pid = 2000

    async def start(
        self,
        name: str,
        args: list[str],
        *,
        cwd: Path | None = None,
        env: object = None,
    ) -> ContractProcess:
        del args, cwd, env
        process = ContractProcess(self.next_pid)
        self.next_pid += 1
        self.processes[name] = process
        return process

    def get(self, name: str) -> ContractProcess | None:
        return self.processes.get(name)

    async def stop_all(self, *, grace: float | None = None) -> None:
        del grace
        for process in self.processes.values():
            if process.is_running:
                await process.stop()


class ContractBackend(FakeBackend):
    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        del project_root
        values = params or {}
        self.calls.append((method, values))
        if method == "get_scene_tree":
            return {
                "scene_path": "res://main.tscn",
                "dirty": False,
                "root": {"name": "Main", "type": "Node", "path": ".", "children": []},
            }
        if method == "create_scene":
            return {
                "scene_path": values["path"],
                "root_name": "Main",
                "root_type": "Node",
                "saved": True,
                "dirty": False,
            }
        if method in ("open_scene", "reload_scene"):
            return {
                "scene_path": values.get("path", "res://main.tscn"),
                "dirty": False,
            }
        if method == "add_node":
            return {"nodes": ["Player"], "dirty": True}
        if method == "set_node_property":
            return {
                "node_path": values["node_path"],
                "name": values["name"],
                "value": values["value"],
                "dirty": True,
            }
        if method == "remove_node":
            return {"removed": values["node_path"], "dirty": True}
        if method == "attach_script":
            return {
                "node_path": values["node_path"],
                "script_path": values["script_path"],
                "dirty": True,
            }
        if method == "save_scene":
            return {"scene_path": "res://main.tscn", "saved": True, "dirty": False}
        if method == "save_scene_as":
            return {"scene_path": values["path"], "saved": True, "dirty": False}
        if method == "create_resource":
            return {
                "path": values["path"],
                "resource_type": values["resource_type"],
                "saved": True,
            }
        if method == "edit_resource":
            return {
                "path": values["path"],
                "resource_type": "RectangleShape2D",
                "saved": True,
            }
        if method == "get_uid":
            return {"path": values["path"], "uid": "uid://contract"}
        return {"method": method}


async def test_all_tools_contract_through_client_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="Contract"\n'
    )
    (project / "player.gd").write_text("extends Node\n")
    (project / "scene.tscn").write_text(
        '[gd_scene format=3]\n[node name="Root" type="Node"]\n'
    )
    (project / "existing.tres").write_text("[gd_resource]")

    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.server.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.server.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.runner.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.runner.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.uid.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.uid.detect_godot_version", detect)
    manager = ContractManager()
    monkeypatch.setattr("gdmcp.runner.ProcessManager", lambda **kwargs: manager)

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del args, kwargs
        return CommandResult(0, "out", "err")

    monkeypatch.setattr("gdmcp.runner.run_command", fake_run_command)
    monkeypatch.setattr("gdmcp.uid.run_command", fake_run_command)

    server = create_server(Settings(project_path=project, kill_grace=0.1), ContractBackend())
    called: set[str] = set()

    async with create_connected_server_and_client_session(server) as session:
        async def call(name: str, arguments: dict[str, object] | None = None) -> JsonObject:
            called.add(name)
            result = await session.call_tool(name, arguments or {})
            assert result.isError is False, (name, result.content)
            assert isinstance(result.structuredContent, dict), name
            return result.structuredContent

        await call("get_godot_version")
        await call("godot_status")
        await call("list_projects", {"root_path": str(tmp_path)})
        await call("get_project_info")
        await call("write_file", {"path": "notes.txt", "content": "hello\n"})
        await call("read_file", {"path": "notes.txt"})
        await call("edit_file", {"path": "notes.txt", "old_text": "hello", "new_text": "world"})
        await call("search_project", {"query": "world"})
        await call("list_resources")

        await call("launch_editor")
        await call("run_project", {"headless": True})
        await call(
            "run_scene",
            {
                "scene": "scene.tscn",
                "headless": True,
                "quit_after": 1,
                "args": ["foo"],
            },
        )
        game = manager.processes[f"game:{project}"]
        game.buffer.append(StreamName.STDOUT, "READY\n")
        await call("get_debug_output")
        await call("wait_for_output", {"pattern": "READY", "timeout": 1.0})
        await call("stop_project", {"target": "all"})
        await call("run_headless_check")
        await call("run_script", {"script_path": "player.gd", "args": ["foo"]})

        await call("get_uid", {"path": "player.gd"})
        await call("update_project_uids", {"dry_run": True})
        await call("update_project_uids", {"dry_run": False})

        await call("create_scene", {"path": "main.tscn"})
        await call("get_scene_tree")
        await call("add_node", {"nodes": [{"name": "Player", "type": "Node"}]})
        await call(
            "set_node_property",
            {
                "node_path": "Player",
                "name": "position",
                "value": {"type": "Vector2", "value": [1, 2]},
            },
        )
        await call("remove_node", {"node_path": "Player"})
        await call("attach_script", {"node_path": "Player", "script_path": "player.gd"})
        await call("save_scene")
        await call("save_scene_as", {"path": "other.tscn"})
        await call("open_scene", {"path": "scene.tscn", "discard": True})
        await call("reload_scene", {"discard": True})
        await call(
            "create_resource",
            {
                "path": "new.tres",
                "resource_type": "RectangleShape2D",
                "properties": {"size": {"type": "Vector2", "value": [4, 6]}},
            },
        )
        await call(
            "edit_resource",
            {"path": "existing.tres", "properties": {"resource_name": "Edited"}},
        )

    assert called == {tool.name for tool in await server.list_tools()}


@pytest.mark.skipif(os.name != "posix", reason="POSIX signal semantics")
@pytest.mark.parametrize("sig_name", ["SIGINT", "SIGTERM", "SIGHUP"])
async def test_signal_cleanup_runs_before_exit(tmp_path: Path, sig_name: str) -> None:
    marker = tmp_path / "cleaned"
    script = tmp_path / "signal_child.py"
    script.write_text(
        "import asyncio\n"
        "import sys\n"
        "from pathlib import Path\n"
        "from gdmcp.server import _run_stdio_with_signals\n"
        "\n"
        "marker = Path(sys.argv[1])\n"
        "\n"
        "async def main() -> None:\n"
        "    cleanup = asyncio.Event()\n"
        "    class Fake:\n"
        "        async def run_stdio_async(self) -> None:\n"
        "            print('READY', flush=True)\n"
        "            try:\n"
        "                await asyncio.Event().wait()\n"
        "            finally:\n"
        "                marker.write_text('cleaned')\n"
        "                cleanup.set()\n"
        "    await _run_stdio_with_signals(Fake(), cleanup)\n"
        "\n"
        "asyncio.run(main())\n"
    )
    env = dict(os.environ)
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        str(script),
        str(marker),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    assert proc.stdout is not None
    line = await asyncio.wait_for(proc.stdout.readline(), timeout=5.0)
    assert line.strip() == b"READY"
    proc.send_signal(getattr(signal, sig_name))
    returncode = await asyncio.wait_for(proc.wait(), timeout=10.0)
    assert returncode == 0
    assert marker.read_text() == "cleaned"
