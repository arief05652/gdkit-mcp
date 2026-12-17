from typing import TypedDict

from .json_types import JsonObject, JsonValue


class GodotStatusResult(TypedDict, total=False):
    godot: JsonObject
    project_path: str | None
    project_error: JsonObject
    daemon: JsonObject
    daemons: list[JsonObject]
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


class ProcessStartResult(TypedDict, total=False):
    process: str
    pid: int
    running: bool
    project_path: str
    binary: str
    godot_version: str
    headless: bool


class StopProjectResult(TypedDict):
    project_path: str
    stopped: list[JsonObject]


class DebugOutputResult(TypedDict, total=False):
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


class HeadlessCheckResult(TypedDict, total=False):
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


class UpdateUidsResult(TypedDict, total=False):
    dry_run: bool
    project_path: str
    missing_uids: list[str]
    count: int
    truncated: bool
    godot_version: str
    ok: bool
    returncode: int
    missing_uids_before: list[str]
    missing_uids_after: list[str]
    updated: list[str]
    updated_count: int
    stdout: str
    stderr: str


class SceneTreeResult(TypedDict):
    scene_path: str
    dirty: bool
    root: JsonObject


class CreateSceneResult(TypedDict):
    scene_path: str
    root_name: str
    root_type: str
    saved: bool


class OpenSceneResult(TypedDict):
    scene_path: str


class ReloadSceneResult(TypedDict):
    scene_path: str


class AddNodeResult(TypedDict):
    nodes: list[str]


class SetNodePropertyResult(TypedDict):
    node_path: str
    name: str
    value: JsonValue


class RemoveNodeResult(TypedDict):
    removed: str


class AttachScriptResult(TypedDict):
    node_path: str
    script_path: str


class SaveSceneResult(TypedDict):
    scene_path: str
    saved: bool


class SaveSceneAsResult(TypedDict):
    scene_path: str
    saved: bool
