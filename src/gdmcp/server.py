from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from .config import Settings
from .daemon import DaemonBackend, DaemonManager
from .errors import GdmcpError
from .files import FileService
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject
from .project import ProjectService, resolve_root
from .runner import ProcessService
from .scene import SceneService
from .uid import UidService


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
    project_service = ProjectService(resolved_settings)
    file_service = FileService(resolved_settings)
    process_service = ProcessService(resolved_settings)
    uid_service = UidService(resolved_settings, daemon_manager)

    @asynccontextmanager
    async def lifespan(_server: FastMCP[None]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            try:
                await process_service.close()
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

    async def _godot_status(project_path: str | None) -> JsonObject:
        godot: JsonObject
        try:
            binary = resolve_godot_binary(resolved_settings.godot_bin)
            version = await detect_godot_version(
                binary,
                timeout=resolved_settings.request_timeout,
            )
            godot = {
                "available": True,
                "binary": binary,
                "version": version.display,
                "raw": version.raw,
                "major": version.major,
                "minor": version.minor,
                "patch": version.patch,
            }
        except GdmcpError as exc:
            godot = {"available": False, "error": exc.to_dict()}
        result: JsonObject = {"godot": godot}
        try:
            root = resolve_root(resolved_settings, project_path)
        except GdmcpError as exc:
            result["project_path"] = None
            result["project_error"] = exc.to_dict()
            return result
        result["project_path"] = str(root)
        result["daemon"] = await daemon_manager.status(root)
        result["daemons"] = list(await daemon_manager.statuses())
        try:
            result["processes"] = process_service.process_status(project_path)
        except GdmcpError:
            result["processes"] = None
        return result

    @server.tool(
        name="godot_status",
        description="Report Godot binary/version, project daemon, and editor/game process status.",
    )
    async def godot_status(project_path: str | None = None) -> JsonObject:
        try:
            return await _godot_status(project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_godot_version",
        description="Return the cached Godot editor version and binary path.",
    )
    async def get_godot_version() -> JsonObject:
        try:
            binary = resolve_godot_binary(resolved_settings.godot_bin)
            version = await detect_godot_version(
                binary,
                timeout=resolved_settings.request_timeout,
            )
            return {
                "binary": binary,
                "version": version.display,
                "raw": version.raw,
                "major": version.major,
                "minor": version.minor,
                "patch": version.patch,
            }
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="list_projects",
        description="Find Godot projects under a directory with bounded depth and entry limits.",
    )
    async def list_projects(
        root_path: str | None = None,
        max_depth: int = 4,
        max_projects: int = 100,
        max_entries: int = 5000,
    ) -> JsonObject:
        try:
            return await project_service.list_projects(
                root_path,
                max_depth=max_depth,
                max_projects=max_projects,
                max_entries=max_entries,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_project_info",
        description="Return cached project.godot metadata and bounded project structure counts.",
    )
    async def get_project_info(
        project_path: str | None = None,
        refresh: bool = False,
    ) -> JsonObject:
        try:
            return await project_service.get_project_info(project_path, refresh=refresh)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="launch_editor",
        description="Launch the Godot editor for a project and track the process.",
    )
    async def launch_editor(project_path: str | None = None) -> JsonObject:
        try:
            return await process_service.launch_editor(project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_project",
        description="Run the project and track its process and bounded debug output.",
    )
    async def run_project(
        project_path: str | None = None,
        headless: bool = False,
    ) -> JsonObject:
        try:
            return await process_service.run_project(project_path, headless=headless)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="stop_project",
        description="Stop the tracked game, editor, or both processes with escalation.",
    )
    async def stop_project(
        project_path: str | None = None,
        target: str = "game",
    ) -> JsonObject:
        try:
            return await process_service.stop_project(project_path, target=target)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_debug_output",
        description="Read bounded process output incrementally from a cursor; works after exit.",
    )
    async def get_debug_output(
        project_path: str | None = None,
        cursor: int = 0,
        max_bytes: int | None = None,
        process: str = "game",
    ) -> JsonObject:
        try:
            return await process_service.get_debug_output(
                project_path,
                cursor=cursor,
                max_bytes=max_bytes,
                process=process,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="wait_for_output",
        description="Wait for new process output or a substring pattern until timeout or exit.",
    )
    async def wait_for_output(
        project_path: str | None = None,
        cursor: int = 0,
        pattern: str | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
        process: str = "game",
    ) -> JsonObject:
        try:
            return await process_service.wait_for_output(
                project_path,
                cursor=cursor,
                pattern=pattern,
                timeout=timeout,
                max_bytes=max_bytes,
                process=process,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="read_file",
        description="Read a UTF-8 text file inside the project with line and byte bounds.",
    )
    async def read_file(
        path: str,
        project_path: str | None = None,
        offset: int = 1,
        limit: int = 400,
        max_bytes: int | None = None,
    ) -> JsonObject:
        try:
            return await file_service.read_file(
                path,
                project_path,
                offset=offset,
                limit=limit,
                max_bytes=max_bytes,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="write_file",
        description="Atomically write a UTF-8 text file inside the project.",
    )
    async def write_file(
        path: str,
        content: str,
        project_path: str | None = None,
        overwrite: bool = True,
    ) -> JsonObject:
        try:
            return await file_service.write_file(
                path,
                content,
                project_path,
                overwrite=overwrite,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="edit_file",
        description="Replace exact text in a project file with unique-match protection.",
    )
    async def edit_file(
        path: str,
        old_text: str,
        new_text: str,
        project_path: str | None = None,
        replace_all: bool = False,
    ) -> JsonObject:
        try:
            return await file_service.edit_file(
                path,
                old_text,
                new_text,
                project_path,
                replace_all=replace_all,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="search_project",
        description="Search project text files for a literal string or regular expression.",
    )
    async def search_project(
        query: str,
        project_path: str | None = None,
        glob: str | None = None,
        case_sensitive: bool = True,
        use_regex: bool = False,
        max_results: int = 100,
        max_files: int = 2000,
        max_file_bytes: int = 1_000_000,
    ) -> JsonObject:
        try:
            return await file_service.search_project(
                query,
                project_path,
                glob=glob,
                case_sensitive=case_sensitive,
                use_regex=use_regex,
                max_results=max_results,
                max_files=max_files,
                max_file_bytes=max_file_bytes,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="list_resources",
        description="List Godot scenes, scripts, shaders, themes, and resources in the project.",
    )
    async def list_resources(
        project_path: str | None = None,
        max_results: int = 500,
    ) -> JsonObject:
        try:
            return await file_service.list_resources(project_path, max_results=max_results)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_headless_check",
        description="Parse-check one GDScript file or every .gd file using headless Godot.",
    )
    async def run_headless_check(
        project_path: str | None = None,
        script_path: str | None = None,
        timeout: float | None = None,
    ) -> JsonObject:
        try:
            return await process_service.run_headless_check(
                project_path,
                script_path=script_path,
                timeout=timeout,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_uid",
        description="Return the Godot 4.4+ resource UID for a project file.",
    )
    async def get_uid(path: str, project_path: str | None = None) -> JsonObject:
        try:
            return await uid_service.get_uid(path, project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="update_project_uids",
        description="Report missing resource UIDs (dry-run) or import the project to update them.",
    )
    async def update_project_uids(
        project_path: str | None = None,
        dry_run: bool = True,
        timeout: float | None = None,
    ) -> JsonObject:
        try:
            return await uid_service.update_project_uids(
                project_path,
                dry_run=dry_run,
                timeout=timeout,
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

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
