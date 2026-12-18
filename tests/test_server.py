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
        "run_tests",
        "import_project",
        "export_project",
        "check_script",
        "create_material",
        "create_shader",
        "create_animation",
        "list_audio_buses",
        "set_audio_bus",
        "create_theme",
        "edit_theme",
        "batch_edit",
        "undo_last_batch",
        "scaffold_project",
        "send_input",
        "take_screenshot",
        "get_game_tree",
        "get_node_info",
        "get_ui_elements",
        "get_game_state",
        "eval_game",
        "wait_for_condition",
        "stop_project",
        "get_debug_output",
        "wait_for_output",
        "read_file",
        "write_file",
        "edit_file",
        "delete_file",
        "move_file",
        "search_project",
        "list_resources",
        "get_project_setting",
        "set_project_setting",
        "get_input_action",
        "set_input_action",
        "remove_input_action",
        "set_autoload",
        "remove_autoload",
        "list_autoloads",
        "run_headless_check",
        "get_uid",
        "update_project_uids",
        "get_scene_tree",
        "get_class_info",
        "get_resource",
        "instantiate_scene",
        "create_inherited_scene",
        "create_scene",
        "open_scene",
        "reload_scene",
        "add_node",
        "set_node_property",
        "set_node_properties",
        "remove_node",
        "rename_node",
        "duplicate_node",
        "reparent_node",
        "add_node_group",
        "remove_node_group",
        "connect_signal",
        "disconnect_signal",
        "attach_script",
        "create_resource",
        "edit_resource",
        "save_scene",
        "save_scene_as",
        "delete_scene",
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

    assert server.instructions is not None
    assert "automated checks" in server.instructions
    assert "timeout arguments are in seconds" in server.instructions
    assert "token usage" in server.instructions

    tools = await server.list_tools()
    assert len(tools) == 76
    wait_tool = next(tool for tool in tools if tool.name == "wait_for_output")
    wait_props = wait_tool.inputSchema.get("properties")
    assert isinstance(wait_props, dict)
    timeout_schema = wait_props.get("timeout")
    assert isinstance(timeout_schema, dict)
    assert "seconds" in str(timeout_schema.get("description", ""))
    scene_tool = next(tool for tool in tools if tool.name == "run_scene")
    assert "visible game window" in (scene_tool.description or "")
    input_tool = next(tool for tool in tools if tool.name == "send_input")
    input_props = input_tool.inputSchema.get("properties")
    assert isinstance(input_props, dict)
    events_schema = input_props.get("events")
    assert isinstance(events_schema, dict)
    assert "ui_right" in str(events_schema.get("description", ""))
    add_tool = next(tool for tool in tools if tool.name == "add_node")
    assert "ColorRect" in (add_tool.description or "")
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
        if method == "set_node_properties":
            return {"updates": values["updates"], "dirty": True}
        if method == "rename_node":
            return {
                "old_path": values["node_path"],
                "node_path": values["new_name"],
                "name": values["new_name"],
                "dirty": True,
            }
        if method == "duplicate_node":
            return {
                "source": values["node_path"],
                "node_path": "Player2",
                "dirty": True,
            }
        if method == "reparent_node":
            return {
                "old_path": values["node_path"],
                "node_path": "Parent/Player",
                "parent": values["new_parent"],
                "dirty": True,
            }
        if method == "add_node_group":
            return {
                "node_path": values["node_path"],
                "group": values["group"],
                "groups": [values["group"]],
                "dirty": True,
            }
        if method == "remove_node_group":
            return {
                "node_path": values["node_path"],
                "group": values["group"],
                "groups": [],
                "removed": True,
                "dirty": True,
            }
        if method == "connect_signal":
            return {
                "source": values["source_path"],
                "signal": values["signal_name"],
                "target": values["target_path"],
                "method": values["method_name"],
                "connected": True,
                "dirty": True,
            }
        if method == "disconnect_signal":
            return {
                "source": values["source_path"],
                "signal": values["signal_name"],
                "target": values["target_path"],
                "method": values["method_name"],
                "disconnected": True,
                "dirty": True,
            }
        if method == "delete_scene":
            return {
                "scene_path": values["path"],
                "deleted": True,
                "closed": False,
                "dirty": False,
            }
        if method == "get_project_setting":
            return {"key": values["key"], "exists": True, "value": "Contract"}
        if method == "set_project_setting":
            return {"key": values["key"], "value": values["value"], "saved": True}
        if method == "get_input_action":
            return {
                "action": values["action"],
                "exists": True,
                "deadzone": 0.5,
                "events": [{"type": "key", "key": "Space", "physical": True}],
            }
        if method == "set_input_action":
            return {
                "action": values["action"],
                "deadzone": values["deadzone"],
                "events": len(values["events"]),
                "saved": True,
            }
        if method == "remove_input_action":
            return {"action": values["action"], "removed": True, "saved": True}
        if method == "set_autoload":
            return {
                "name": values["name"],
                "path": values["path"],
                "enabled": values["enabled"],
                "saved": True,
            }
        if method == "remove_autoload":
            return {"name": values["name"], "removed": True, "saved": True}
        if method == "list_autoloads":
            return {"autoloads": [], "count": 0}
        if method == "get_uid":
            return {"path": values["path"], "uid": "uid://contract"}
        if method == "get_class_info":
            return {
                "class_name": values["class_name"],
                "parent": "Node",
                "instantiable": True,
                "is_node": True,
                "is_resource": False,
                "properties": [],
            }
        if method == "get_resource":
            return {
                "path": values["path"],
                "resource_type": "RectangleShape2D",
                "properties": {"size": {"type": "Vector2", "value": [4.0, 6.0]}},
            }
        if method == "instantiate_scene":
            return {
                "scene_path": values["scene_path"],
                "node_path": "Child",
                "name": "Child",
                "parent": values["parent"],
                "dirty": True,
            }
        if method == "create_inherited_scene":
            return {
                "scene_path": values["path"],
                "base_path": values["base_path"],
                "root_name": "Root",
                "saved": True,
                "dirty": False,
            }
        if method == "get_scene_status":
            return {"has_scene": False, "scene_path": None, "dirty": False}
        if method == "create_animation":
            return {
                "path": values["path"],
                "resource_type": "Animation",
                "tracks": len(values["tracks"]),
                "length": values["length"],
                "loop_mode": values["loop_mode"],
                "saved": True,
            }
        if method == "list_audio_buses":
            return {
                "buses": [{"index": 0, "name": "Master", "volume_db": 0.0, "mute": False, "solo": False, "send": ""}],
                "count": 1,
            }
        if method == "set_audio_bus":
            return {
                "name": values["name"],
                "index": 1,
                "created": True,
                "volume_db": values.get("volume_db", 0.0),
                "mute": values.get("mute", False),
                "solo": values.get("solo", False),
                "send": values.get("send", "Master"),
                "path": "res://default_bus_layout.tres",
                "saved": True,
            }
        if method in ("create_theme", "edit_theme"):
            return {
                "path": values["path"],
                "resource_type": "Theme",
                "applied": values.get("properties", []),
                "saved": True,
            }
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
    (project / "export_presets.cfg").write_text('[preset.0]\nname="Linux"\n')

    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.server.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.server.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.runner.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.runner.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.uid.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.uid.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.testing.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.testing.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.project_ops.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.project_ops.detect_godot_version", detect)
    monkeypatch.setattr("gdmcp.diagnostics.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.diagnostics.detect_godot_version", detect)
    manager = ContractManager()
    monkeypatch.setattr("gdmcp.runner.ProcessManager", lambda **kwargs: manager)

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del args, kwargs
        return CommandResult(0, "out", "err")

    monkeypatch.setattr("gdmcp.runner.run_command", fake_run_command)
    monkeypatch.setattr("gdmcp.uid.run_command", fake_run_command)
    monkeypatch.setattr("gdmcp.testing.run_command", fake_run_command)
    monkeypatch.setattr("gdmcp.project_ops.run_command", fake_run_command)
    monkeypatch.setattr("gdmcp.diagnostics.run_command", fake_run_command)

    async def fake_bridge_request(
        self: object,
        root: Path,
        method: str,
        params: JsonObject,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        del self, root, timeout
        if method == "input":
            events = params.get("events")
            return {"sent": len(events) if isinstance(events, list) else 0}
        if method == "get_scene_tree":
            return {
                "scene_path": "res://main.tscn",
                "root": {"name": "Main", "type": "Node", "path": ".", "children": []},
            }
        if method == "get_node_info":
            return {
                "path": params.get("node_path", "."),
                "name": "Main",
                "type": "Node",
                "script": None,
                "groups": [],
                "properties": {},
                "child_count": 0,
            }
        if method == "get_ui_elements":
            return {"elements": [], "count": 0, "truncated": False}
        if method == "get_state":
            return {
                "scene_path": "res://main.tscn",
                "pid": 123,
                "headless": True,
                "fps": 60.0,
                "frames_drawn": 1,
                "process_frames": 1,
                "physics_frames": 1,
                "time_scale": 1.0,
                "paused": False,
                "window_size": [320, 180],
                "root_child_count": 1,
                "engine_version": "4.8.stable",
            }
        if method == "eval":
            return {
                "expression": params.get("expression", ""),
                "node_path": params.get("node_path", "."),
                "value": True,
                "truthy": True,
            }
        return {"path": params.get("path", ""), "width": 320, "height": 180, "bytes": 123}

    monkeypatch.setattr("gdmcp.runner.ProcessService._bridge_request", fake_bridge_request)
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
        await call("move_file", {"path": "notes.txt", "destination": "moved.txt"})
        await call("delete_file", {"path": "moved.txt"})
        await call("list_resources")
        await call("get_project_setting", {"key": "application/config/name"})
        await call(
            "set_project_setting",
            {"key": "application/config/name", "value": "Contract2"},
        )
        await call("get_input_action", {"action": "jump"})
        await call(
            "set_input_action",
            {"action": "jump", "events": [{"type": "key", "key": "Space"}]},
        )
        await call("remove_input_action", {"action": "jump"})
        await call("set_autoload", {"name": "Game", "path": "player.gd"})
        await call("list_autoloads")
        await call("remove_autoload", {"name": "Game"})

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
        await call("send_input", {"events": [{"type": "action", "action": "jump"}]})
        await call("take_screenshot", {"path": "screenshots/contract.png"})
        game = manager.processes[f"game:{project}"]
        game.buffer.append(StreamName.STDOUT, "READY\n")
        await call("get_debug_output")
        await call("wait_for_output", {"pattern": "READY", "timeout": 1.0})
        await call("get_game_tree")
        await call("get_node_info", {"node_path": "."})
        await call("get_ui_elements")
        await call("get_game_state")
        await call("eval_game", {"expression": "name"})
        await call("wait_for_condition", {"expression": "true", "timeout": 1.0})
        await call("stop_project", {"target": "all"})
        await call("run_headless_check")
        await call("run_script", {"script_path": "player.gd", "args": ["foo"]})
        await call("run_tests", {"path": "."})
        await call("import_project")
        await call("export_project", {"preset": "Linux", "output_path": "build/game.x86_64"})

        await call("get_uid", {"path": "player.gd"})
        await call("update_project_uids", {"dry_run": True})
        await call("update_project_uids", {"dry_run": False})

        await call("create_scene", {"path": "main.tscn"})
        await call(
            "get_scene_tree",
            {"node_path": ".", "properties": ["name", "position"]},
        )
        await call("get_class_info", {"class_name": "Node2D"})
        await call("get_resource", {"path": "existing.tres"})
        await call(
            "instantiate_scene",
            {"scene_path": "scene.tscn", "parent": "."},
        )
        await call(
            "create_inherited_scene",
            {"path": "inherited.tscn", "base_path": "scene.tscn"},
        )
        await call("add_node", {"nodes": [{"name": "Player", "type": "Node"}]})
        await call(
            "set_node_property",
            {
                "node_path": "Player",
                "name": "position",
                "value": {"type": "Vector2", "value": [1, 2]},
            },
        )
        await call(
            "set_node_properties",
            {
                "updates": [
                    {"node_path": "Player", "name": "position", "value": [3, 4]},
                ]
            },
        )
        await call("rename_node", {"node_path": "Player", "new_name": "Hero"})
        await call("duplicate_node", {"node_path": "Hero", "new_name": "Hero2"})
        await call("reparent_node", {"node_path": "Hero2", "new_parent": "."})
        await call("add_node_group", {"node_path": "Hero", "group": "players"})
        await call("remove_node_group", {"node_path": "Hero", "group": "players"})
        await call(
            "connect_signal",
            {
                "source_path": "Hero",
                "signal_name": "ready",
                "target_path": "Hero",
                "method_name": "_ready",
            },
        )
        await call(
            "disconnect_signal",
            {
                "source_path": "Hero",
                "signal_name": "ready",
                "target_path": "Hero",
                "method_name": "_ready",
            },
        )
        await call("remove_node", {"node_path": "Player"})
        await call("attach_script", {"node_path": "Player", "script_path": "player.gd"})
        await call("save_scene", {"overwrite": False})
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
        await call("check_script", {"path": "player.gd"})
        await call(
            "create_material",
            {"path": "mat.tres", "properties": {"metallic": 0.5}},
        )
        await call(
            "create_shader",
            {"path": "shader.gdshader", "code": "shader_type canvas_item;\n"},
        )
        await call(
            "create_animation",
            {
                "path": "anim.tres",
                "tracks": [
                    {
                        "type": "value",
                        "path": "Sprite:visible",
                        "keys": [{"time": 0, "value": True}],
                    }
                ],
            },
        )
        await call("list_audio_buses")
        await call("set_audio_bus", {"name": "SFX", "volume_db": -6.0})
        await call(
            "create_theme",
            {
                "path": "theme.tres",
                "properties": [
                    {
                        "kind": "color",
                        "theme_type": "Button",
                        "name": "font_color",
                        "value": "#ff0000",
                    }
                ],
            },
        )
        await call(
            "edit_theme",
            {
                "path": "existing.tres",
                "properties": [
                    {
                        "kind": "font_size",
                        "theme_type": "Button",
                        "name": "font_size",
                        "value": 20,
                    }
                ],
            },
        )
        await call(
            "batch_edit",
            {
                "edits": [
                    {
                        "path": "scene.tscn",
                        "operations": [{"op": "remove_node", "node_path": "Player"}],
                    }
                ]
            },
        )
        await call("undo_last_batch")
        await call("scaffold_project", {"path": str(tmp_path / "scaffold"), "template": "2d"})
        await call("delete_scene", {"path": "scene.tscn"})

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
