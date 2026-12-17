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


class EditFileResult(TypedDict):
    path: str
    replacements: int
    bytes_written: int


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
