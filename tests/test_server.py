from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from gdmcp.config import Settings
from gdmcp.godot import GodotVersion
from gdmcp.json_types import JsonObject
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

    version_result = await server.call_tool("get_godot_version", {})
    assert version_result
    status_result = await server.call_tool("godot_status", {})
    assert status_result
