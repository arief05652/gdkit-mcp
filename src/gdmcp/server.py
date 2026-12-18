import asyncio
import importlib.metadata
import logging
import os
import signal
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, cast

from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from .batch import BatchService
from .config import Settings
from .daemon import DaemonBackend, DaemonManager
from .diagnostics import ScriptDiagnosticsService
from .domain import DomainService
from .errors import GdmcpError
from .files import FileService
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject
from .progress import ProgressCallback
from .project import ProjectService, resolve_root
from .project_ops import ProjectOpsService
from .project_settings import ProjectSettingsService
from .results import (
    AddNodeGroupResult,
    AddNodeResult,
    AttachScriptResult,
    BatchEditResult,
    ClassInfoResult,
    ConnectSignalResult,
    CreateAnimationResult,
    CreateInheritedSceneResult,
    CreateResourceResult,
    CreateSceneResult,
    CreateShaderResult,
    DebugOutputResult,
    DeleteFileResult,
    DeleteSceneResult,
    DisconnectSignalResult,
    DuplicateNodeResult,
    EditFileResult,
    EditResourceResult,
    EvalGameResult,
    ExportProjectResult,
    GameNodeInfoResult,
    GameStateResult,
    GameTreeResult,
    GetInputActionResult,
    GetUidResult,
    GodotStatusResult,
    HeadlessCheckResult,
    ImportProjectResult,
    InstantiateSceneResult,
    ListAudioBusesResult,
    ListAutoloadsResult,
    ListProjectsResult,
    ListResourcesResult,
    MoveFileResult,
    OpenSceneResult,
    ProcessStartResult,
    ProjectInfoResult,
    ProjectSettingResult,
    ReadFileResult,
    ReloadSceneResult,
    RemoveAutoloadResult,
    RemoveInputActionResult,
    RemoveNodeGroupResult,
    RemoveNodeResult,
    RenameNodeResult,
    ReparentNodeResult,
    ResourceInfoResult,
    RunScriptResult,
    RunTestsResult,
    SaveSceneAsResult,
    SaveSceneResult,
    ScaffoldProjectResult,
    SceneTreeResult,
    ScreenshotResult,
    ScriptDiagnosticsResult,
    SearchProjectResult,
    SendInputResult,
    SetAudioBusResult,
    SetAutoloadResult,
    SetInputActionResult,
    SetNodePropertiesResult,
    SetNodePropertyResult,
    SetProjectSettingResult,
    StopProjectResult,
    ThemeResult,
    UiElementsResult,
    UndoBatchResult,
    UpdateUidsResult,
    VersionResult,
    WaitForConditionResult,
    WaitForOutputResult,
    WriteFileResult,
)
from .runner import ProcessService
from .scaffold import ScaffoldService
from .scene import SceneService
from .testing import SuiteRunner
from .uid import UidService

TimeoutParam = Annotated[
    float | None,
    Field(description="Timeout in seconds (not milliseconds), max 300."),
]
PropertyValueParam = Annotated[
    object,
    Field(
        description=(
            "Plain JSON for primitives and arrays. Complex Godot types accept simple forms "
            "based on the property type (Vector2: [x,y] or {x,y}; Color: [r,g,b,a], "
            "{r,g,b,a}, or '#rrggbb') or the typed wrapper "
            '{"type":"Vector2","value":[x,y]}.'
        )
    ),
]
InputEventsParam = Annotated[
    list[dict[str, object]],
    Field(
        description=(
            "Each event is one of: "
            '{"type":"action","action":"ui_right","pressed":true|false}; '
            '{"type":"key","key":"Right","pressed":true|false}; '
            '{"type":"mouse_motion","position":[x,y],"relative":[dx,dy]}; '
            '{"type":"mouse_button","position":[x,y],"button":"left","pressed":true|false}. '
            "Key names use Godot names like Right, Space, Enter, Escape, A. "
            "Pressed keys/actions stay held until a matching pressed:false event is sent."
        )
    ),
]
NodeSpecsParam = Annotated[
    list[dict[str, object]],
    Field(
        description=(
            'Each node spec is {"name":"Background","type":"ColorRect","parent":".",'
            '"properties":{...}}. name is required; type defaults to Node; parent defaults to ".".'
        )
    ),
]
NodeUpdatesParam = Annotated[
    list[dict[str, object]],
    Field(
        description=(
            'Each update is {"node_path":"Background","name":"size","value":...}. '
            "Complex values use the same simple or typed wrapper forms as set_node_property."
        )
    ),
]


def _tool_error(exc: GdmcpError) -> ToolError:
    message = f"{exc.code.value}: {exc.message}"
    if exc.hint:
        message += f" Hint: {exc.hint}"
    return ToolError(message)


def _package_version() -> str:
    try:
        return importlib.metadata.version("gdmcp")
    except importlib.metadata.PackageNotFoundError:
        return "0.1.0"


def configure_logging(debug: bool) -> None:
    logger = logging.getLogger("gdmcp")
    logger.setLevel(logging.DEBUG if debug else logging.WARNING)
    if debug and not any(isinstance(handler, logging.StreamHandler) for handler in logger.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.propagate = False


def _annotations(
    *,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool = False,
) -> ToolAnnotations:
    return ToolAnnotations(
        readOnlyHint=read_only,
        destructiveHint=destructive,
        idempotentHint=idempotent,
        openWorldHint=open_world,
    )


def _progress_reporter(ctx: Context[Any, Any, Any]) -> ProgressCallback:
    async def report(
        progress: float,
        total: float | None = None,
        message: str | None = None,
    ) -> None:
        if ctx.request_context is None:
            return
        await ctx.report_progress(progress, total, message)

    return report


async def _run_stdio_with_signals(
    server: FastMCP,
    cleanup_event: asyncio.Event | None = None,
) -> None:
    loop = asyncio.get_running_loop()
    shutdown = asyncio.Event()
    installed: list[tuple[int, Any]] = []

    def request_shutdown() -> None:
        shutdown.set()

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if not isinstance(sig, int):
            continue
        try:
            loop.add_signal_handler(sig, request_shutdown)
        except (NotImplementedError, RuntimeError, ValueError):
            try:
                previous = signal.getsignal(sig)

                def fallback(
                    signum: int,
                    frame: object,
                    *,
                    _loop: asyncio.AbstractEventLoop = loop,
                ) -> None:
                    del signum, frame
                    _loop.call_soon_threadsafe(request_shutdown)

                signal.signal(sig, fallback)
                installed.append((sig, previous))
            except (OSError, ValueError):
                continue
        else:
            installed.append((sig, None))

    server_task = asyncio.create_task(server.run_stdio_async())
    shutdown_task = asyncio.create_task(shutdown.wait())
    try:
        done, _ = await asyncio.wait(
            {server_task, shutdown_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if server_task in done:
            await server_task
            return
        server_task.cancel()
        if cleanup_event is not None:
            try:
                await asyncio.wait_for(cleanup_event.wait(), timeout=15.0)
            except TimeoutError:
                print("gdmcp: shutdown cleanup timed out", file=sys.stderr, flush=True)
        else:
            try:
                await asyncio.wait_for(server_task, timeout=15.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
        try:
            sys.stdout.flush()
            sys.stderr.flush()
        except (OSError, ValueError):
            pass
        # The stdio transport can keep a worker thread blocked on stdin after
        # cancellation; exit once cleanup has completed so the signal is honored.
        os._exit(0)
    finally:
        if not server_task.done():
            server_task.cancel()
        if not shutdown_task.done():
            shutdown_task.cancel()
        try:
            await shutdown_task
        except asyncio.CancelledError:
            pass
        for sig, previous in installed:
            try:
                if previous is None:
                    loop.remove_signal_handler(sig)
                else:
                    signal.signal(sig, previous)
            except (OSError, ValueError):
                pass


def create_server(
    settings: Settings | None = None,
    manager: DaemonBackend | None = None,
    *,
    cleanup_event: asyncio.Event | None = None,
) -> FastMCP:
    resolved_settings = settings if settings is not None else Settings.from_env()
    daemon_manager = manager if manager is not None else DaemonManager(resolved_settings)
    service = SceneService(resolved_settings, daemon_manager)
    project_service = ProjectService(resolved_settings)
    project_settings_service = ProjectSettingsService(resolved_settings, daemon_manager)

    async def invalidate_script(root: Path, res_path: str) -> None:
        invalidator = getattr(daemon_manager, "invalidate_script", None)
        if invalidator is None:
            return
        await invalidator(root, res_path)

    async def notify_file_deleted(root: Path, res_path: str) -> None:
        if not res_path.lower().endswith((".tscn", ".scn")):
            return
        await daemon_manager.request(root, "file_deleted", {"path": res_path})

    file_service = FileService(
        resolved_settings,
        on_script_changed=invalidate_script,
        on_file_deleted=notify_file_deleted,
    )
    process_service = ProcessService(resolved_settings)
    project_ops_service = ProjectOpsService(resolved_settings)
    test_service = SuiteRunner(resolved_settings)
    uid_service = UidService(resolved_settings, daemon_manager)
    diagnostics_service = ScriptDiagnosticsService(resolved_settings)
    domain_service = DomainService(resolved_settings, daemon_manager)
    batch_service = BatchService(resolved_settings, daemon_manager)
    scaffold_service = ScaffoldService(resolved_settings)

    async def with_script_diagnostics(
        result: JsonObject,
        project_path: str | None,
    ) -> JsonObject:
        result["ok"] = True
        result["diagnostics"] = []
        result["diagnostics_error"] = None
        path = result.get("path")
        if not isinstance(path, str) or not path.lower().endswith(".gd"):
            return result
        try:
            checked = await diagnostics_service.check_script(path, project_path)
            result["ok"] = bool(checked.get("ok", False))
            diagnostics = checked.get("diagnostics")
            result["diagnostics"] = diagnostics if isinstance(diagnostics, list) else []
        except GdmcpError as exc:
            result["diagnostics_error"] = exc.message
        return result

    @asynccontextmanager
    async def lifespan(_server: FastMCP[None]) -> AsyncIterator[None]:
        try:
            yield
        finally:
            try:
                try:
                    await process_service.close()
                finally:
                    await daemon_manager.close()
            finally:
                if cleanup_event is not None:
                    cleanup_event.set()

    server = FastMCP(
        "gdmcp",
        instructions=(
            "Godot 4 GDScript project server. Scene edits happen in a persistent "
            "in-memory working copy; call save_scene or save_scene_as to persist. "
            "Verify gameplay and UI changes with automated checks instead of asking "
            "the user to play the game. Inspect live game state with get_game_tree, "
            "get_node_info, get_ui_elements, get_game_state, eval_game, and "
            "wait_for_condition. For gameplay logic, write suites under tests/ and run "
            "them with run_tests (or use run_script/run_headless_check). Inspect classes "
            "and resources with get_class_info and get_resource. For visual checks, "
            "run non-headless, drive input with send_input, inspect with "
            "take_screenshot, and always stop the process with stop_project. Before "
            "starting a non-headless process, tell the user that a game window will "
            "open and that you will close it after the check. GDScript writes/edits "
            "return structured diagnostics; re-check with check_script. Use domain "
            "helpers for materials, shaders, animations, audio buses, and themes. "
            "Use batch_edit for multi-scene edits with automatic rollback and "
            "undo_last_batch to undo; use scaffold_project for new projects. After "
            "implementing a feature, report a short input/output token usage summary "
            "when your client exposes token usage. All timeout arguments are in "
            "seconds; use 1.5 for 1500 ms."
        ),
        lifespan=lifespan,
    )
    server._mcp_server.version = _package_version()

    async def _godot_status(project_path: str | None) -> GodotStatusResult:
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
        result: GodotStatusResult = {
            "godot": godot,
            "project_path": None,
            "project_error": None,
            "daemon": None,
            "daemons": None,
            "processes": None,
        }
        try:
            root = resolve_root(resolved_settings, project_path)
        except GdmcpError as exc:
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
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def godot_status(project_path: str | None = None) -> GodotStatusResult:
        try:
            return await _godot_status(project_path)
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_godot_version",
        description="Return the cached Godot editor version and binary path.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_godot_version() -> VersionResult:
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
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def list_projects(
        root_path: str | None = None,
        max_depth: int = 4,
        max_projects: int = 100,
        max_entries: int = 5000,
    ) -> ListProjectsResult:
        try:
            return cast(
                ListProjectsResult,
                await project_service.list_projects(
                    root_path,
                    max_depth=max_depth,
                    max_projects=max_projects,
                    max_entries=max_entries,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_project_info",
        description="Return cached project.godot metadata and bounded project structure counts.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_project_info(
        project_path: str | None = None,
        refresh: bool = False,
    ) -> ProjectInfoResult:
        try:
            return cast(
                ProjectInfoResult,
                await project_service.get_project_info(project_path, refresh=refresh),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="launch_editor",
        description="Launch the Godot editor for a project and track the process.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def launch_editor(project_path: str | None = None) -> ProcessStartResult:
        try:
            return cast(
                ProcessStartResult,
                await process_service.launch_editor(project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_project",
        description=(
            "Run the project and track its process and bounded debug output. "
            "headless=false opens a visible game window; tell the user before calling. "
            "Prefer headless=true for automated checks when screenshots are unnecessary."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def run_project(
        project_path: str | None = None,
        headless: bool = False,
        scene: str | None = None,
        quit_after: int | None = None,
        args: list[str] | None = None,
    ) -> ProcessStartResult:
        try:
            return cast(
                ProcessStartResult,
                await process_service.run_project(
                    project_path,
                    headless=headless,
                    scene=scene,
                    quit_after=quit_after,
                    args=args,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_scene",
        description=(
            "Run a specific scene with optional headless mode, quit-after, and user args. "
            "headless=false opens a visible game window; tell the user before calling. "
            "Use send_input and take_screenshot for automated verification, then stop_project."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def run_scene(
        scene: str,
        project_path: str | None = None,
        headless: bool = False,
        quit_after: int | None = None,
        args: list[str] | None = None,
    ) -> ProcessStartResult:
        try:
            return cast(
                ProcessStartResult,
                await process_service.run_scene(
                    scene,
                    project_path,
                    headless=headless,
                    quit_after=quit_after,
                    args=args,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="send_input",
        description=(
            "Inject action, key, mouse motion, or mouse button input into the running game "
            "for automated gameplay verification."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def send_input(
        events: InputEventsParam,
        project_path: str | None = None,
    ) -> SendInputResult:
        try:
            return cast(
                SendInputResult,
                await process_service.send_input(events, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="take_screenshot",
        description=(
            "Capture the running game viewport to a PNG inside the project for automated "
            "visual verification. Inspect the returned path after send_input."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def take_screenshot(
        project_path: str | None = None,
        path: str | None = None,
    ) -> ScreenshotResult:
        try:
            return cast(
                ScreenshotResult,
                await process_service.take_screenshot(project_path, path=path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="stop_project",
        description=(
            "Stop the tracked game, editor, or both processes with escalation. "
            "Call after non-headless test runs to close the game window."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def stop_project(
        project_path: str | None = None,
        target: str = "game",
    ) -> StopProjectResult:
        try:
            return cast(
                StopProjectResult,
                await process_service.stop_project(project_path, target=target),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_debug_output",
        description="Read bounded process output incrementally from a cursor; works after exit.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_debug_output(
        project_path: str | None = None,
        cursor: int = 0,
        max_bytes: int | None = None,
        process: str = "game",
    ) -> DebugOutputResult:
        try:
            return cast(
                DebugOutputResult,
                await process_service.get_debug_output(
                    project_path,
                    cursor=cursor,
                    max_bytes=max_bytes,
                    process=process,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="wait_for_output",
        description=(
            "Wait for new process output or a substring pattern until timeout or exit. "
            "Timeout is in seconds, not milliseconds. Returns when any new output arrives "
            "if pattern is omitted; game input and gameplay do not produce output."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def wait_for_output(
        ctx: Context[Any, Any, Any],
        project_path: str | None = None,
        cursor: int = 0,
        pattern: str | None = None,
        timeout: TimeoutParam = None,
        max_bytes: int | None = None,
        process: str = "game",
    ) -> WaitForOutputResult:
        try:
            return cast(
                WaitForOutputResult,
                await process_service.wait_for_output(
                    project_path,
                    cursor=cursor,
                    pattern=pattern,
                    timeout=timeout,
                    max_bytes=max_bytes,
                    process=process,
                    progress=_progress_reporter(ctx),
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_game_tree",
        description=(
            "Inspect the running game's live scene tree and properties through the game "
            "bridge. Use this instead of the working-copy get_scene_tree for runtime state."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def get_game_tree(
        project_path: str | None = None,
        include_properties: bool = True,
        node_path: str | None = None,
        properties: list[str] | None = None,
        max_depth: int = 32,
    ) -> GameTreeResult:
        try:
            return cast(
                GameTreeResult,
                await process_service.get_game_tree(
                    project_path,
                    include_properties=include_properties,
                    node_path=node_path,
                    properties=properties,
                    max_depth=max_depth,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_node_info",
        description="Inspect one live game node: type, script, groups, properties, and child count.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def get_node_info(
        node_path: str = ".",
        project_path: str | None = None,
        properties: list[str] | None = None,
    ) -> GameNodeInfoResult:
        try:
            return cast(
                GameNodeInfoResult,
                await process_service.get_node_info(
                    node_path,
                    project_path,
                    properties=properties,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_ui_elements",
        description=(
            "List live Control nodes in the running game with text, visibility, disabled "
            "state, and global rect for UI verification."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def get_ui_elements(
        project_path: str | None = None,
        visible_only: bool = False,
        max_results: int = 500,
    ) -> UiElementsResult:
        try:
            return cast(
                UiElementsResult,
                await process_service.get_ui_elements(
                    project_path,
                    visible_only=visible_only,
                    max_results=max_results,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_game_state",
        description=(
            "Read live game state: scene path, pid, fps, frame counts, time scale, paused, "
            "window size, and engine version."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def get_game_state(project_path: str | None = None) -> GameStateResult:
        try:
            return cast(
                GameStateResult,
                await process_service.get_game_state(project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="eval_game",
        description=(
            "Evaluate a read-only GDScript expression against a live game node, for example "
            "get_node(\"Dragon\").animation or state. Assignments, IO, and mutating methods "
            "are blocked."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def eval_game(
        expression: str,
        project_path: str | None = None,
        node_path: str = ".",
        args: list[object] | None = None,
    ) -> EvalGameResult:
        try:
            return cast(
                EvalGameResult,
                await process_service.eval_game(
                    expression,
                    project_path,
                    node_path=node_path,
                    args=args,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="wait_for_condition",
        description=(
            "Poll a read-only GDScript expression against a live game node until it is truthy "
            "or timeout expires. Timeout and interval are in seconds."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=True,
        ),
    )
    async def wait_for_condition(
        expression: str,
        project_path: str | None = None,
        node_path: str = ".",
        timeout: TimeoutParam = None,
        interval: float = 0.1,
    ) -> WaitForConditionResult:
        try:
            return cast(
                WaitForConditionResult,
                await process_service.wait_for_condition(
                    expression,
                    project_path,
                    node_path=node_path,
                    timeout=timeout,
                    interval=interval,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="read_file",
        description="Read a UTF-8 text file inside the project with line and byte bounds.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def read_file(
        path: str,
        project_path: str | None = None,
        offset: int = 1,
        limit: int = 400,
        max_bytes: int | None = None,
    ) -> ReadFileResult:
        try:
            return cast(
                ReadFileResult,
                await file_service.read_file(
                    path,
                    project_path,
                    offset=offset,
                    limit=limit,
                    max_bytes=max_bytes,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="write_file",
        description="Atomically write a UTF-8 text file inside the project.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def write_file(
        path: str,
        content: str,
        project_path: str | None = None,
        overwrite: bool = True,
    ) -> WriteFileResult:
        try:
            result = await file_service.write_file(
                path,
                content,
                project_path,
                overwrite=overwrite,
            )
            return cast(
                WriteFileResult,
                await with_script_diagnostics(result, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="edit_file",
        description="Replace exact text in a project file with unique-match protection.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def edit_file(
        path: str,
        old_text: str,
        new_text: str,
        project_path: str | None = None,
        replace_all: bool = False,
    ) -> EditFileResult:
        try:
            result = await file_service.edit_file(
                path,
                old_text,
                new_text,
                project_path,
                replace_all=replace_all,
            )
            return cast(
                EditFileResult,
                await with_script_diagnostics(result, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="delete_file",
        description=(
            "Delete a text or resource file inside the project. If a deleted .tscn/.scn file is "
            "the active daemon scene, its working copy is closed automatically. Prefer "
            "delete_scene for active scenes when you need dirty-scene confirmation."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def delete_file(
        path: str,
        project_path: str | None = None,
    ) -> DeleteFileResult:
        try:
            return cast(
                DeleteFileResult,
                await file_service.delete_file(path, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="move_file",
        description="Move or rename a file inside the project.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def move_file(
        path: str,
        destination: str,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> MoveFileResult:
        try:
            return cast(
                MoveFileResult,
                await file_service.move_file(
                    path,
                    destination,
                    project_path,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="search_project",
        description="Search project text files for a literal string or regular expression.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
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
    ) -> SearchProjectResult:
        try:
            return cast(
                SearchProjectResult,
                await file_service.search_project(
                    query,
                    project_path,
                    glob=glob,
                    case_sensitive=case_sensitive,
                    use_regex=use_regex,
                    max_results=max_results,
                    max_files=max_files,
                    max_file_bytes=max_file_bytes,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="list_resources",
        description="List Godot scenes, scripts, shaders, themes, and resources in the project.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def list_resources(
        project_path: str | None = None,
        max_results: int = 500,
    ) -> ListResourcesResult:
        try:
            return cast(
                ListResourcesResult,
                await file_service.list_resources(project_path, max_results=max_results),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_project_setting",
        description="Read one project.godot setting through Godot ProjectSettings.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_project_setting(
        key: str,
        project_path: str | None = None,
    ) -> ProjectSettingResult:
        try:
            return cast(
                ProjectSettingResult,
                await project_settings_service.get_project_setting(key, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_project_setting",
        description=(
            "Set one project.godot setting using a typed or plain JSON value. Common types accept "
            "simple forms: Color [r,g,b,a], {r,g,b,a}, or '#rrggbb'; Vector2 [x,y] or {x,y}. "
            'Typed wrapper: {"type":"Color","value":[r,g,b,a]}.'
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def set_project_setting(
        key: str,
        value: PropertyValueParam,
        project_path: str | None = None,
    ) -> SetProjectSettingResult:
        try:
            project_service.invalidate(project_path)
            return cast(
                SetProjectSettingResult,
                await project_settings_service.set_project_setting(key, value, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_input_action",
        description="Return one input map action and its event bindings.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_input_action(
        action: str,
        project_path: str | None = None,
    ) -> GetInputActionResult:
        try:
            return cast(
                GetInputActionResult,
                await project_settings_service.get_input_action(action, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_input_action",
        description="Create or replace one input map action and its event bindings.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def set_input_action(
        action: str,
        events: list[dict[str, object]],
        project_path: str | None = None,
        deadzone: float = 0.5,
    ) -> SetInputActionResult:
        try:
            project_service.invalidate(project_path)
            return cast(
                SetInputActionResult,
                await project_settings_service.set_input_action(
                    action,
                    events,
                    project_path,
                    deadzone=deadzone,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="remove_input_action",
        description="Remove one input map action from project.godot.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def remove_input_action(
        action: str,
        project_path: str | None = None,
    ) -> RemoveInputActionResult:
        try:
            project_service.invalidate(project_path)
            return cast(
                RemoveInputActionResult,
                await project_settings_service.remove_input_action(action, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_autoload",
        description="Add or replace a GDScript autoload in project.godot.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def set_autoload(
        name: str,
        path: str,
        project_path: str | None = None,
        enabled: bool = True,
    ) -> SetAutoloadResult:
        try:
            project_service.invalidate(project_path)
            return cast(
                SetAutoloadResult,
                await project_settings_service.set_autoload(
                    name,
                    path,
                    project_path,
                    enabled=enabled,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="remove_autoload",
        description="Remove an autoload from project.godot.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def remove_autoload(
        name: str,
        project_path: str | None = None,
    ) -> RemoveAutoloadResult:
        try:
            project_service.invalidate(project_path)
            return cast(
                RemoveAutoloadResult,
                await project_settings_service.remove_autoload(name, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="list_autoloads",
        description="List autoload entries configured in project.godot.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def list_autoloads(
        project_path: str | None = None,
    ) -> ListAutoloadsResult:
        try:
            return cast(
                ListAutoloadsResult,
                await project_settings_service.list_autoloads(project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_headless_check",
        description=(
            "Parse-check one GDScript file or every .gd file using headless Godot. "
            "Timeout is in seconds."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def run_headless_check(
        ctx: Context[Any, Any, Any],
        project_path: str | None = None,
        script_path: str | None = None,
        timeout: TimeoutParam = None,
    ) -> HeadlessCheckResult:
        try:
            return cast(
                HeadlessCheckResult,
                await process_service.run_headless_check(
                    project_path,
                    script_path=script_path,
                    timeout=timeout,
                    progress=_progress_reporter(ctx),
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_script",
        description=(
            "Run a GDScript file once in Godot and return stdout/stderr. Defaults to headless "
            "with the Dummy audio driver. Set headless=false to use a visible display and real "
            "audio driver for live audio/visual checks; set audio_driver to force a driver. "
            "For headless audio tests, stop players and await a short timer (~0.2s) before quit "
            "so the Dummy driver releases AudioStreamPlayback objects without ObjectDB leak "
            "warnings. Timeout is in seconds."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def run_script(
        script_path: str,
        project_path: str | None = None,
        args: list[str] | None = None,
        timeout: TimeoutParam = None,
        headless: bool = True,
        audio_driver: str | None = None,
    ) -> RunScriptResult:
        try:
            return cast(
                RunScriptResult,
                await process_service.run_script(
                    script_path,
                    project_path,
                    args=args,
                    timeout=timeout,
                    headless=headless,
                    audio_driver=audio_driver,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="run_tests",
        description=(
            "Discover and run GDScript test suites under a project directory. Suite scripts "
            "extend res://.godot/gdmcp/test_suite.gd and define test_* methods, with optional "
            "setup, teardown, setup_suite, and teardown_suite methods. Timeout is in seconds "
            "and covers the whole run."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
    )
    async def run_tests(
        project_path: str | None = None,
        path: str = "tests",
        filter: str | None = None,
        timeout: TimeoutParam = None,
    ) -> RunTestsResult:
        try:
            return cast(
                RunTestsResult,
                await test_service.run_tests(
                    project_path,
                    path=path,
                    filter=filter,
                    timeout=timeout,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="import_project",
        description=(
            "Reimport project assets with headless Godot (--import). Timeout is in seconds."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def import_project(
        project_path: str | None = None,
        timeout: TimeoutParam = None,
    ) -> ImportProjectResult:
        try:
            return cast(
                ImportProjectResult,
                await project_ops_service.import_project(
                    project_path,
                    timeout=timeout,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="export_project",
        description=(
            "Export the project with a named preset from export_presets.cfg to an output "
            "path inside the project. Uses --export-release by default; set debug=true for "
            "--export-debug. Timeout is in seconds."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def export_project(
        preset: str,
        output_path: str,
        project_path: str | None = None,
        debug: bool = False,
        timeout: TimeoutParam = None,
    ) -> ExportProjectResult:
        try:
            return cast(
                ExportProjectResult,
                await project_ops_service.export_project(
                    preset,
                    output_path,
                    project_path,
                    debug=debug,
                    timeout=timeout,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_uid",
        description="Return the Godot 4.4+ resource UID for a project file.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_uid(path: str, project_path: str | None = None) -> GetUidResult:
        try:
            return cast(GetUidResult, await uid_service.get_uid(path, project_path))
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="update_project_uids",
        description=(
            "Report missing resource UIDs (dry-run) or import the project to update them. "
            "Timeout is in seconds."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def update_project_uids(
        ctx: Context[Any, Any, Any],
        project_path: str | None = None,
        dry_run: bool = True,
        timeout: TimeoutParam = None,
    ) -> UpdateUidsResult:
        try:
            return cast(
                UpdateUidsResult,
                await uid_service.update_project_uids(
                    project_path,
                    dry_run=dry_run,
                    timeout=timeout,
                    progress=_progress_reporter(ctx),
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_scene_tree",
        description="Return the working-copy scene tree, node paths, and properties.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_scene_tree(
        project_path: str | None = None,
        include_properties: bool = True,
        node_path: str | None = None,
        properties: list[str] | None = None,
    ) -> SceneTreeResult:
        try:
            return cast(
                SceneTreeResult,
                await service.get_scene_tree(
                    project_path,
                    include_properties=include_properties,
                    node_path=node_path,
                    properties=properties,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_class_info",
        description=(
            "Return ClassDB metadata for a built-in Godot class: parent, instantiable flags, "
            "and properties with type, hint_string, usage, and default value."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_class_info(
        class_name: str,
        project_path: str | None = None,
    ) -> ClassInfoResult:
        try:
            return cast(
                ClassInfoResult,
                await service.get_class_info(class_name, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="get_resource",
        description=(
            "Load a resource file through Godot and return its type and serialized properties. "
            "Pass properties to filter the returned property names."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def get_resource(
        path: str,
        project_path: str | None = None,
        properties: list[str] | None = None,
    ) -> ResourceInfoResult:
        try:
            return cast(
                ResourceInfoResult,
                await service.get_resource(
                    path,
                    project_path,
                    properties=properties,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="instantiate_scene",
        description=(
            "Add an instance of another scene as a child of a node in the working-copy scene. "
            "Optional properties are applied to the instance root."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def instantiate_scene(
        scene_path: str,
        project_path: str | None = None,
        parent: str = ".",
        name: str | None = None,
        properties: dict[str, object] | None = None,
    ) -> InstantiateSceneResult:
        try:
            return cast(
                InstantiateSceneResult,
                await service.instantiate_scene(
                    scene_path,
                    project_path,
                    parent=parent,
                    name=name,
                    properties=properties,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_inherited_scene",
        description=(
            "Create a new .tscn inherited from an existing scene and open it as the working copy. "
            "Requires discard=true if the current scene has unsaved changes."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def create_inherited_scene(
        path: str,
        base_path: str,
        project_path: str | None = None,
        root_name: str | None = None,
        overwrite: bool = False,
        discard: bool = False,
    ) -> CreateInheritedSceneResult:
        try:
            return cast(
                CreateInheritedSceneResult,
                await service.create_inherited_scene(
                    path,
                    base_path,
                    project_path,
                    root_name=root_name,
                    overwrite=overwrite,
                    discard=discard,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_scene",
        description="Create a new scene working copy and save its initial file.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def create_scene(
        path: str,
        project_path: str | None = None,
        root_name: str | None = None,
        root_type: str = "Node",
        overwrite: bool = False,
        discard: bool = False,
    ) -> CreateSceneResult:
        try:
            return cast(
                CreateSceneResult,
                await service.create_scene(
                    path,
                    project_path,
                    root_name=root_name,
                    root_type=root_type,
                    overwrite=overwrite,
                    discard=discard,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="open_scene",
        description="Load a scene from disk into the working copy; requires discard=true if dirty.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def open_scene(
        path: str,
        project_path: str | None = None,
        discard: bool = False,
    ) -> OpenSceneResult:
        try:
            return cast(
                OpenSceneResult,
                await service.open_scene(path, project_path, discard=discard),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="reload_scene",
        description="Reload the current scene from disk; requires discard=true if dirty.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def reload_scene(
        project_path: str | None = None,
        discard: bool = False,
    ) -> ReloadSceneResult:
        try:
            return cast(
                ReloadSceneResult,
                await service.reload_scene(project_path, discard=discard),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="add_node",
        description=(
            'Add one or more nodes with typed properties to the working-copy scene. Example: '
            '{"nodes":[{"name":"Background","type":"ColorRect","parent":".",'
            '"properties":{"size":[800,600],"color":[0.04,0.06,0.12,1]}}]}.'
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def add_node(
        nodes: NodeSpecsParam,
        project_path: str | None = None,
    ) -> AddNodeResult:
        try:
            return cast(
                AddNodeResult,
                await service.add_node(nodes, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_node_property",
        description=(
            "Set one property on a node using a typed or plain JSON value. Simple forms work "
            "for common types: Vector2 [x,y] or {x,y}; Color [r,g,b,a], {r,g,b,a}, or '#rrggbb'; "
            'Rect2 [x,y,w,h]. Typed wrapper: {"type":"Vector2","value":[x,y]}.'
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def set_node_property(
        node_path: str,
        name: str,
        value: PropertyValueParam,
        project_path: str | None = None,
    ) -> SetNodePropertyResult:
        try:
            return cast(
                SetNodePropertyResult,
                await service.set_node_property(node_path, name, value, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_node_properties",
        description=(
            "Set multiple node properties atomically in the working-copy scene. Example: "
            '{"updates":[{"node_path":"Background","name":"size","value":[800,600]}]}.'
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def set_node_properties(
        updates: NodeUpdatesParam,
        project_path: str | None = None,
    ) -> SetNodePropertiesResult:
        try:
            return cast(
                SetNodePropertiesResult,
                await service.set_node_properties(updates, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="remove_node",
        description="Remove a node and its children from the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def remove_node(node_path: str, project_path: str | None = None) -> RemoveNodeResult:
        try:
            return cast(
                RemoveNodeResult,
                await service.remove_node(node_path, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="rename_node",
        description="Rename a node in the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def rename_node(
        node_path: str,
        new_name: str,
        project_path: str | None = None,
    ) -> RenameNodeResult:
        try:
            return cast(
                RenameNodeResult,
                await service.rename_node(node_path, new_name, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="duplicate_node",
        description="Duplicate a node and its children in the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def duplicate_node(
        node_path: str,
        project_path: str | None = None,
        new_name: str | None = None,
        parent: str | None = None,
    ) -> DuplicateNodeResult:
        try:
            return cast(
                DuplicateNodeResult,
                await service.duplicate_node(
                    node_path,
                    project_path,
                    new_name=new_name,
                    parent=parent,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="reparent_node",
        description="Move a node under a new parent in the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def reparent_node(
        node_path: str,
        new_parent: str,
        project_path: str | None = None,
        new_name: str | None = None,
        keep_global_transform: bool = True,
    ) -> ReparentNodeResult:
        try:
            return cast(
                ReparentNodeResult,
                await service.reparent_node(
                    node_path,
                    new_parent,
                    project_path,
                    new_name=new_name,
                    keep_global_transform=keep_global_transform,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="attach_script",
        description="Attach a GDScript file inside the project to a node.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def attach_script(
        node_path: str,
        script_path: str,
        project_path: str | None = None,
    ) -> AttachScriptResult:
        try:
            return cast(
                AttachScriptResult,
                await service.attach_script(node_path, script_path, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="add_node_group",
        description="Add a node to a persistent group in the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def add_node_group(
        node_path: str,
        group: str,
        project_path: str | None = None,
        persistent: bool = True,
    ) -> AddNodeGroupResult:
        try:
            return cast(
                AddNodeGroupResult,
                await service.add_node_group(
                    node_path,
                    group,
                    project_path,
                    persistent=persistent,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="remove_node_group",
        description="Remove a node from a group in the working-copy scene.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def remove_node_group(
        node_path: str,
        group: str,
        project_path: str | None = None,
    ) -> RemoveNodeGroupResult:
        try:
            return cast(
                RemoveNodeGroupResult,
                await service.remove_node_group(node_path, group, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="connect_signal",
        description="Connect a node signal to a method on another node.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=True,
        ),
    )
    async def connect_signal(
        source_path: str,
        signal_name: str,
        target_path: str,
        method_name: str,
        project_path: str | None = None,
        persistent: bool = True,
        deferred: bool = False,
    ) -> ConnectSignalResult:
        try:
            return cast(
                ConnectSignalResult,
                await service.connect_signal(
                    source_path,
                    signal_name,
                    target_path,
                    method_name,
                    project_path,
                    persistent=persistent,
                    deferred=deferred,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="disconnect_signal",
        description="Disconnect a signal connection between two nodes.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def disconnect_signal(
        source_path: str,
        signal_name: str,
        target_path: str,
        method_name: str,
        project_path: str | None = None,
    ) -> DisconnectSignalResult:
        try:
            return cast(
                DisconnectSignalResult,
                await service.disconnect_signal(
                    source_path,
                    signal_name,
                    target_path,
                    method_name,
                    project_path,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_resource",
        description="Create a Godot resource file with typed properties.",
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def create_resource(
        path: str,
        resource_type: str,
        project_path: str | None = None,
        properties: dict[str, object] | None = None,
        overwrite: bool = False,
    ) -> CreateResourceResult:
        try:
            return cast(
                CreateResourceResult,
                await service.create_resource(
                    path,
                    resource_type,
                    project_path,
                    properties=properties,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="edit_resource",
        description="Load a resource file, set typed properties, and save it.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def edit_resource(
        path: str,
        properties: dict[str, object],
        project_path: str | None = None,
    ) -> EditResourceResult:
        try:
            return cast(
                EditResourceResult,
                await service.edit_resource(path, properties, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="save_scene",
        description="Save the working-copy scene to its current path.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def save_scene(
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> SaveSceneResult:
        try:
            return cast(
                SaveSceneResult,
                await service.save_scene(project_path, overwrite=overwrite),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="save_scene_as",
        description="Save the working-copy scene to a new path and make it current.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def save_scene_as(
        path: str,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> SaveSceneAsResult:
        try:
            return cast(
                SaveSceneAsResult,
                await service.save_scene_as(path, project_path, overwrite=overwrite),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="delete_scene",
        description="Delete a scene file and close it if it is the active working copy.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def delete_scene(
        path: str,
        project_path: str | None = None,
        discard: bool = False,
    ) -> DeleteSceneResult:
        try:
            return cast(
                DeleteSceneResult,
                await service.delete_scene(path, project_path, discard=discard),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="check_script",
        description=(
            "Check a GDScript file with headless Godot --check-only and return "
            "structured diagnostics with file, line, column, and message."
        ),
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def check_script(
        path: str,
        project_path: str | None = None,
        timeout: TimeoutParam = None,
    ) -> ScriptDiagnosticsResult:
        try:
            return cast(
                ScriptDiagnosticsResult,
                await diagnostics_service.check_script(
                    path,
                    project_path,
                    timeout=timeout,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_material",
        description=(
            "Create a material resource (.tres/.material), defaulting to "
            "StandardMaterial3D, with typed properties."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def create_material(
        path: str,
        material_type: str = "StandardMaterial3D",
        properties: dict[str, object] | None = None,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> CreateResourceResult:
        try:
            return cast(
                CreateResourceResult,
                await domain_service.create_material(
                    path,
                    material_type,
                    properties,
                    project_path,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_shader",
        description="Write a Godot shader source file (.gdshader/.shader).",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def create_shader(
        path: str,
        code: str,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> CreateShaderResult:
        try:
            return cast(
                CreateShaderResult,
                await domain_service.create_shader(
                    path,
                    code,
                    project_path,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_animation",
        description=(
            "Create an Animation resource with value/3D/method tracks and keys. "
            "Each track is {type, path, keys:[{time, value, transition?}]}."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def create_animation(
        path: str,
        tracks: list[dict[str, object]],
        project_path: str | None = None,
        length: float = 1.0,
        loop_mode: str = "none",
        overwrite: bool = False,
    ) -> CreateAnimationResult:
        try:
            return cast(
                CreateAnimationResult,
                await domain_service.create_animation(
                    path,
                    tracks,
                    project_path,
                    length=length,
                    loop_mode=loop_mode,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="list_audio_buses",
        description="List Godot audio buses from the active project audio layout.",
        annotations=_annotations(
            read_only=True,
            destructive=False,
            idempotent=True,
        ),
    )
    async def list_audio_buses(project_path: str | None = None) -> ListAudioBusesResult:
        try:
            return cast(
                ListAudioBusesResult,
                await domain_service.list_audio_buses(project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="set_audio_bus",
        description=(
            "Create or update an audio bus (volume_db, mute, solo, send) and save "
            "the project default bus layout."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def set_audio_bus(
        name: str,
        project_path: str | None = None,
        volume_db: float | None = None,
        mute: bool | None = None,
        solo: bool | None = None,
        send: str | None = None,
    ) -> SetAudioBusResult:
        try:
            return cast(
                SetAudioBusResult,
                await domain_service.set_audio_bus(
                    name,
                    project_path,
                    volume_db=volume_db,
                    mute=mute,
                    solo=solo,
                    send=send,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="create_theme",
        description=(
            "Create a Theme resource and apply color/font_size/constant entries. "
            "Each entry is {kind, theme_type, name, value}."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=False,
            idempotent=False,
        ),
    )
    async def create_theme(
        path: str,
        properties: list[dict[str, object]] | None = None,
        project_path: str | None = None,
        overwrite: bool = False,
    ) -> ThemeResult:
        try:
            return cast(
                ThemeResult,
                await domain_service.create_theme(
                    path,
                    properties,
                    project_path,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="edit_theme",
        description="Load an existing Theme resource, update entries, and save it.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=True,
        ),
    )
    async def edit_theme(
        path: str,
        properties: list[dict[str, object]],
        project_path: str | None = None,
    ) -> ThemeResult:
        try:
            return cast(
                ThemeResult,
                await domain_service.edit_theme(path, properties, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="batch_edit",
        description=(
            "Apply operations across multiple scenes atomically. Each edit is "
            "{path, operations:[{op, ...}]}. On failure all scene files are rolled "
            "back. Supported ops: set_node_property, set_node_properties, add_node, "
            "remove_node, rename_node, duplicate_node, reparent_node, attach_script, "
            "add_node_group, remove_node_group, connect_signal, disconnect_signal, "
            "instantiate_scene."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def batch_edit(
        edits: list[dict[str, object]],
        project_path: str | None = None,
    ) -> BatchEditResult:
        try:
            return cast(
                BatchEditResult,
                await batch_service.batch_edit(edits, project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="undo_last_batch",
        description="Restore scene files from the last successful batch_edit in this session.",
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def undo_last_batch(project_path: str | None = None) -> UndoBatchResult:
        try:
            return cast(
                UndoBatchResult,
                await batch_service.undo_last_batch(project_path),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    @server.tool(
        name="scaffold_project",
        description=(
            "Create a new Godot project scaffold (project.godot, main.tscn, main.gd) "
            "with template empty, 2d, or 3d."
        ),
        annotations=_annotations(
            read_only=False,
            destructive=True,
            idempotent=False,
        ),
    )
    async def scaffold_project(
        path: str | None = None,
        name: str | None = None,
        template: str = "2d",
        overwrite: bool = False,
    ) -> ScaffoldProjectResult:
        try:
            return cast(
                ScaffoldProjectResult,
                await scaffold_service.scaffold_project(
                    path,
                    name,
                    template=template,
                    overwrite=overwrite,
                ),
            )
        except GdmcpError as exc:
            raise _tool_error(exc) from exc

    return server


def main() -> None:
    try:
        settings = Settings.from_env()
    except GdmcpError as exc:
        raise SystemExit(f"{exc.code.value}: {exc.message}") from exc
    configure_logging(settings.debug)
    cleanup_event = asyncio.Event()
    server = create_server(settings, cleanup_event=cleanup_event)
    asyncio.run(_run_stdio_with_signals(server, cleanup_event))
