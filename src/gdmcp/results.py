from typing import TypedDict

from .json_types import JsonObject, JsonValue


class GodotStatusResult(TypedDict):
    godot: JsonObject
    project_path: str | None
    project_error: JsonObject | None
    daemon: JsonObject | None
    daemons: list[JsonObject] | None
    processes: JsonObject | None


class VersionResult(TypedDict):
    binary: str
    version: str
    raw: str
    major: int
    minor: int
    patch: int | None


class ListProjectsResult(TypedDict):
    root_path: str
    projects: list[JsonObject]
    count: int
    truncated: bool
    entries_scanned: int


class ProjectInfoResult(TypedDict):
    project_path: str
    name: str
    config_version: int | None
    main_scene: str | None
    features: list[str]
    godot_version: str | None
    structure: JsonObject
    cached: bool


class ProcessStartResult(TypedDict):
    process: str
    pid: int
    running: bool
    project_path: str
    binary: str
    godot_version: str
    headless: bool | None


class StopProjectResult(TypedDict):
    project_path: str
    stopped: list[JsonObject]


class RunScriptResult(TypedDict):
    ok: bool
    returncode: int
    script_path: str
    stdout: str
    stderr: str
    godot_version: str
    headless: bool
    audio_driver: str | None


class DebugOutputResult(TypedDict):
    entries: list[JsonObject]
    cursor: int
    dropped: bool
    truncated: bool
    has_more: bool
    process: str
    project_path: str
    pid: int
    running: bool
    returncode: int | None


class WaitForOutputResult(DebugOutputResult):
    matched: bool
    timed_out: bool
    process_exited: bool


class ReadFileResult(TypedDict):
    path: str
    content: str
    start_line: int
    end_line: int | None
    lines: int
    has_more: bool
    truncated: bool
    bytes: int


class WriteFileResult(TypedDict):
    path: str
    bytes_written: int
    created: bool
    ok: bool
    diagnostics: list[JsonObject]
    diagnostics_error: str | None


class EditFileResult(TypedDict):
    path: str
    replacements: int
    bytes_written: int
    ok: bool
    diagnostics: list[JsonObject]
    diagnostics_error: str | None


class SearchProjectResult(TypedDict):
    query: str
    matches: list[JsonObject]
    count: int
    truncated: bool
    files_scanned: int


class ListResourcesResult(TypedDict):
    resources: list[JsonObject]
    count: int
    truncated: bool
    scanned_entries: int


class HeadlessCheckResult(TypedDict):
    ok: bool
    returncode: int
    script_path: str | None
    failed_script: str | None
    scripts_checked: int
    stdout: str
    stderr: str
    godot_version: str
    truncated: bool


class GetUidResult(TypedDict):
    path: str
    uid: str | None
    godot_version: str


class UpdateUidsResult(TypedDict):
    dry_run: bool
    project_path: str
    missing_uids: list[str] | None
    count: int | None
    truncated: bool
    godot_version: str
    ok: bool | None
    returncode: int | None
    missing_uids_before: list[str] | None
    missing_uids_after: list[str] | None
    updated: list[str] | None
    updated_count: int | None
    stdout: str | None
    stderr: str | None


class SceneTreeResult(TypedDict):
    scene_path: str
    dirty: bool
    root: JsonObject


class CreateSceneResult(TypedDict):
    scene_path: str
    root_name: str
    root_type: str
    saved: bool
    dirty: bool


class OpenSceneResult(TypedDict):
    scene_path: str
    dirty: bool


class ReloadSceneResult(TypedDict):
    scene_path: str
    dirty: bool


class AddNodeResult(TypedDict):
    nodes: list[str]
    dirty: bool


class SetNodePropertyResult(TypedDict):
    node_path: str
    name: str
    value: JsonValue
    dirty: bool


class RemoveNodeResult(TypedDict):
    removed: str
    dirty: bool


class AttachScriptResult(TypedDict):
    node_path: str
    script_path: str
    dirty: bool


class SaveSceneResult(TypedDict):
    scene_path: str
    saved: bool
    dirty: bool


class SaveSceneAsResult(TypedDict):
    scene_path: str
    saved: bool
    dirty: bool


class CreateResourceResult(TypedDict):
    path: str
    resource_type: str
    saved: bool


class EditResourceResult(TypedDict):
    path: str
    resource_type: str
    saved: bool


class DeleteFileResult(TypedDict):
    path: str
    deleted: bool


class MoveFileResult(TypedDict):
    source: str
    destination: str
    moved: bool


class RenameNodeResult(TypedDict):
    old_path: str
    node_path: str
    name: str
    dirty: bool


class DuplicateNodeResult(TypedDict):
    source: str
    node_path: str
    dirty: bool


class ReparentNodeResult(TypedDict):
    old_path: str
    node_path: str
    parent: str
    dirty: bool


class SetNodePropertiesResult(TypedDict):
    updates: list[JsonObject]
    dirty: bool


class AddNodeGroupResult(TypedDict):
    node_path: str
    group: str
    groups: list[str]
    dirty: bool


class RemoveNodeGroupResult(TypedDict):
    node_path: str
    group: str
    groups: list[str]
    removed: bool
    dirty: bool


class ConnectSignalResult(TypedDict):
    source: str
    signal: str
    target: str
    method: str
    connected: bool
    dirty: bool


class DisconnectSignalResult(TypedDict):
    source: str
    signal: str
    target: str
    method: str
    disconnected: bool
    dirty: bool


class DeleteSceneResult(TypedDict):
    scene_path: str
    deleted: bool
    closed: bool
    dirty: bool


class ProjectSettingResult(TypedDict):
    key: str
    exists: bool
    value: JsonValue


class SetProjectSettingResult(TypedDict):
    key: str
    value: JsonValue
    saved: bool


class SetInputActionResult(TypedDict):
    action: str
    deadzone: float
    events: int
    saved: bool


class RemoveInputActionResult(TypedDict):
    action: str
    removed: bool
    saved: bool


class GetInputActionResult(TypedDict):
    action: str
    exists: bool
    deadzone: float | None
    events: list[JsonObject] | None


class SetAutoloadResult(TypedDict):
    name: str
    path: str
    enabled: bool
    saved: bool


class RemoveAutoloadResult(TypedDict):
    name: str
    removed: bool
    saved: bool


class ListAutoloadsResult(TypedDict):
    autoloads: list[JsonObject]
    count: int


class SendInputResult(TypedDict):
    sent: int
    process: str


class ScreenshotResult(TypedDict):
    path: str
    absolute_path: str
    width: int
    height: int
    bytes: int


class GameTreeResult(TypedDict):
    scene_path: str
    root: JsonObject


class GameNodeInfoResult(TypedDict):
    path: str
    name: str
    type: str
    script: str | None
    groups: list[str]
    properties: JsonObject
    child_count: int


class UiElementsResult(TypedDict):
    elements: list[JsonObject]
    count: int
    truncated: bool


class GameStateResult(TypedDict):
    scene_path: str
    pid: int
    headless: bool
    fps: float
    frames_drawn: int
    process_frames: int
    physics_frames: int
    time_scale: float
    paused: bool
    window_size: list[int]
    root_child_count: int
    engine_version: str


class EvalGameResult(TypedDict):
    expression: str
    node_path: str
    value: JsonValue
    truthy: bool


class WaitForConditionResult(TypedDict):
    expression: str
    matched: bool
    timed_out: bool
    value: JsonValue
    attempts: int
    elapsed_seconds: float


class ClassInfoResult(TypedDict):
    class_name: str
    parent: str | None
    instantiable: bool
    is_node: bool
    is_resource: bool
    properties: list[JsonObject]


class ResourceInfoResult(TypedDict):
    path: str
    resource_type: str
    properties: JsonObject


class InstantiateSceneResult(TypedDict):
    scene_path: str
    node_path: str
    name: str
    parent: str
    dirty: bool


class CreateInheritedSceneResult(TypedDict):
    scene_path: str
    base_path: str
    root_name: str
    saved: bool
    dirty: bool


class RunTestsResult(TypedDict):
    ok: bool
    returncode: int
    path: str
    filter: str | None
    total: int
    passed: int
    failed: int
    suites: list[JsonObject]
    tests: list[JsonObject]
    error: str | None
    stdout: str
    stderr: str
    godot_version: str


class ImportProjectResult(TypedDict):
    ok: bool
    returncode: int
    project_path: str
    stdout: str
    stderr: str
    godot_version: str


class ExportProjectResult(TypedDict):
    ok: bool
    returncode: int
    preset: str
    debug: bool
    output_path: str
    absolute_path: str
    bytes: int
    stdout: str
    stderr: str
    godot_version: str


class ScriptDiagnosticsResult(TypedDict):
    path: str
    ok: bool
    returncode: int
    diagnostics: list[JsonObject]
    stdout: str
    stderr: str
    godot_version: str


class CreateShaderResult(TypedDict):
    path: str
    bytes_written: int
    created: bool


class CreateAnimationResult(TypedDict):
    path: str
    resource_type: str
    tracks: int
    length: float
    loop_mode: str
    saved: bool


class ListAudioBusesResult(TypedDict):
    buses: list[JsonObject]
    count: int


class SetAudioBusResult(TypedDict):
    name: str
    index: int
    created: bool
    volume_db: float
    mute: bool
    solo: bool
    send: str
    path: str
    saved: bool


class ThemeResult(TypedDict):
    path: str
    resource_type: str
    applied: list[JsonObject]
    saved: bool


class BatchEditResult(TypedDict):
    ok: bool
    scenes: list[JsonObject]
    saved: bool
    undo_available: bool


class UndoBatchResult(TypedDict):
    undone: bool
    restored: list[str]


class ScaffoldProjectResult(TypedDict):
    project_path: str
    name: str
    template: str
    files: list[str]
    main_scene: str
    saved: bool
