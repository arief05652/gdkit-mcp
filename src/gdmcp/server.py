from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from .config import Settings
from .daemon import DaemonBackend, DaemonManager
from .errors import GdmcpError
from .json_types import JsonObject
from .scene import SceneService


def _tool_error(exc: GdmcpError) -> ToolError:
    message = f"{exc.code.value}: {exc.message}"
    if exc.hint:
        message += f" Hint: {exc.hint}"
    return ToolError(message)


def create_server(
    settings: Settings | None = None,
    manager: DaemonBackend | None = None,
) -> FastMCP:
    resolved_settings = settings if settings is not None else Settings.from_env()
    daemon_manager = manager if manager is not None else DaemonManager(resolved_settings)
    service = SceneService(resolved_settings, daemon_manager)

    @asynccontextmanager
    async def lifespan(_server: FastMCP[None]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await daemon_manager.close()

    server = FastMCP(
        "gdmcp",
        instructions=(
            "Godot 4 GDScript project server. Scene edits happen in a persistent "
            "in-memory working copy; call save_scene or save_scene_as to persist."
        ),
        lifespan=lifespan,
    )

    @server.tool(
        name="get_scene_tree",
        description="Return the working-copy scene tree, node paths, and properties.",
    )
    async def get_scene_tree(
        project_path: str | None = None,
        include_properties: bool = True,
    ) -> JsonObject:
        try:
            return await service.get_scene_tree(
                project_path,
                include_properties=include_properties,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_scene",
        description="Create a new scene working copy and save its initial file.",
    )
    async def create_scene(
        path: str,
        project_path: str | None = None,
        root_name: str | None = None,
        root_type: str = "Node",
        overwrite: bool = False,
    ) -> JsonObject:
        try:
            return await service.create_scene(
                path,
                project_path,
                root_name=root_name,
                root_type=root_type,
                overwrite=overwrite,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="open_scene",
        description="Load a scene from disk into the working copy, discarding unsaved edits.",
    )
    async def open_scene(path: str, project_path: str | None = None) -> JsonObject:
        try:
            return await service.open_scene(path, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="reload_scene",
        description="Reload the current scene from disk, discarding unsaved edits.",
    )
    async def reload_scene(project_path: str | None = None) -> JsonObject:
        try:
            return await service.reload_scene(project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="add_node",
        description="Add one or more nodes with typed properties to the working-copy scene.",
    )
    async def add_node(
        nodes: list[dict[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        try:
            return await service.add_node(nodes, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_node_property",
        description="Set one property on a node using a typed or plain JSON value.",
    )
    async def set_node_property(
        node_path: str,
        name: str,
        value: object,
        project_path: str | None = None,
    ) -> JsonObject:
        try:
            return await service.set_node_property(node_path, name, value, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="remove_node",
        description="Remove a node and its children from the working-copy scene.",
    )
    async def remove_node(node_path: str, project_path: str | None = None) -> JsonObject:
        try:
            return await service.remove_node(node_path, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="attach_script",
        description="Attach a GDScript file inside the project to a node.",
    )
    async def attach_script(
        node_path: str,
        script_path: str,
        project_path: str | None = None,
    ) -> JsonObject:
        try:
            return await service.attach_script(node_path, script_path, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="save_scene",
        description="Save the working-copy scene to its current path.",
    )
    async def save_scene(project_path: str | None = None) -> JsonObject:
        try:
            return await service.save_scene(project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="save_scene_as",
        description="Save the working-copy scene to a new path and make it current.",
    )
    async def save_scene_as(
        path: str,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> JsonObject:
        try:
            return await service.save_scene_as(path, project_path, overwrite=overwrite)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    return server


def main() -> None:
    try:
        settings = Settings.from_env()
    except GdmcpError as exc:
        raise SystemExit(f"{exc.code.value}: {exc.message}") from exc
    create_server(settings).run()
