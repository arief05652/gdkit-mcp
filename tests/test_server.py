from pathlib import Path

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from gdmcp.config import Settings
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

    async def close(self) -> None:
        self.closed = True


async def test_server_registers_phase_two_tools(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    backend = FakeBackend()
    server = create_server(Settings(project_path=project), backend)
    tools = await server.list_tools()
    assert {tool.name for tool in tools} == {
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
    result = await server.call_tool("get_scene_tree", {})
    assert result
