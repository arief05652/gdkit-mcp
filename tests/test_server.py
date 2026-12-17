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
    assert len(tools) == 27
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
