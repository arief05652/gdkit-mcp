import copy
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_root

DEFAULT_SKIP_DIRS = frozenset(
    {
        ".godot",
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".venv",
        "venv",
    }
)
_FEATURE_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_GODOT_VERSION_RE = re.compile(r"^\d+\.\d+")
DEFAULT_INFO_CACHE_TTL = 5.0


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def resolve_root(settings: Settings, project_path: str | None) -> Path:
    if project_path is not None:
        return resolve_project_root(project_path)
    if settings.project_path is None:
        raise _invalid(
            "Project path is required",
            hint="Set GDMCP_PROJECT or pass project_path.",
        )
    return settings.project_path


def require_project_root(root: Path) -> Path:
    resolved = resolve_project_root(root)
    if not (resolved / "project.godot").is_file():
        raise GdmcpError(
            ErrorCode.NOT_FOUND,
            f"Not a Godot project: {resolved}",
            hint="Pass a directory containing project.godot.",
        )
    return resolved


def _validate_bounded_int(name: str, value: object, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise _invalid(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def _skip_dir(name: str) -> bool:
    return name.startswith(".") or name in DEFAULT_SKIP_DIRS


@dataclass(frozen=True, slots=True)
class WalkResult:
    files: tuple[Path, ...]
    truncated: bool
    entries_scanned: int


def walk_project_files(
    root: Path,
    *,
    max_depth: int = 8,
    max_entries: int = 5000,
    extensions: frozenset[str] | None = None,
    skip_dirs: frozenset[str] = DEFAULT_SKIP_DIRS,
) -> WalkResult:
    root_resolved = resolve_project_root(root)
    max_depth = _validate_bounded_int("max_depth", max_depth, 0, 20)
    max_entries = _validate_bounded_int("max_entries", max_entries, 1, 100000)
    files: list[Path] = []
    entries_scanned = 0
    truncated = False
    stack: list[tuple[Path, int]] = [(root_resolved, 0)]
    while stack:
        directory, depth = stack.pop()
        try:
            entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
        except OSError:
            truncated = True
            continue
        subdirs: list[Path] = []
        for entry in entries:
            entries_scanned += 1
            if entries_scanned > max_entries:
                truncated = True
                stack.clear()
                break
            try:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.startswith(".") or entry.name in skip_dirs:
                        continue
                    if depth < max_depth:
                        subdirs.append(Path(entry.path))
                    else:
                        truncated = True
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
            except OSError:
                continue
            path = Path(entry.path)
            if extensions is None or path.suffix.lower() in extensions:
                files.append(path)
        stack.extend((subdir, depth + 1) for subdir in reversed(subdirs))
    return WalkResult(files=tuple(files), truncated=truncated, entries_scanned=entries_scanned)


@dataclass(frozen=True, slots=True)
class ProjectMetadata:
    config_version: int | None
    name: str | None
    main_scene: str | None
    features: tuple[str, ...]

    @property
    def godot_version(self) -> str | None:
        for feature in self.features:
            if _GODOT_VERSION_RE.match(feature):
                return feature
        return None


def _parse_string_value(raw: str) -> str | None:
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        inner = value[1:-1]
        return inner.replace('\\"', '"').replace("\\\\", "\\").replace("\\n", "\n")
    return None


def parse_project_metadata(text: str) -> ProjectMetadata:
    section = ""
    values: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        full_key = f"{section}/{key.strip()}" if section else key.strip()
        values[full_key] = value.strip()
    config_version: int | None = None
    config_raw = values.get("config_version")
    if config_raw is not None:
        try:
            config_version = int(config_raw)
        except ValueError:
            config_version = None
    name = None
    name_raw = values.get("application/config/name")
    if name_raw is not None:
        name = _parse_string_value(name_raw)
    main_scene = None
    main_raw = values.get("application/run/main_scene")
    if main_raw is not None:
        main_scene = _parse_string_value(main_raw)
    features: list[str] = []
    features_raw = values.get("application/config/features")
    if features_raw is not None:
        features = [match.group(1).replace('\\"', '"') for match in _FEATURE_RE.finditer(features_raw)]
    return ProjectMetadata(
        config_version=config_version,
        name=name,
        main_scene=main_scene,
        features=tuple(features),
    )


def _read_metadata(root: Path) -> ProjectMetadata:
    path = root / "project.godot"
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as handle:
            text = handle.read(256 * 1024)
    except OSError:
        return ProjectMetadata(None, None, None, ())
    return parse_project_metadata(text)


class ProjectService:
    def __init__(self, settings: Settings, *, info_cache_ttl: float = DEFAULT_INFO_CACHE_TTL) -> None:
        self._settings = settings
        self._cache_ttl = info_cache_ttl
        self._info_cache: dict[Path, tuple[float, JsonObject]] = {}

    def invalidate(self, project_path: str | None = None) -> None:
        if project_path is None:
            if self._settings.project_path is not None:
                self._info_cache.pop(self._settings.project_path, None)
            return
        try:
            root = resolve_project_root(project_path)
        except GdmcpError:
            return
        self._info_cache.pop(root, None)

    async def list_projects(
        self,
        root_path: str | None = None,
        *,
        max_depth: int = 4,
        max_projects: int = 100,
        max_entries: int = 5000,
    ) -> JsonObject:
        max_depth = _validate_bounded_int("max_depth", max_depth, 0, 10)
        max_projects = _validate_bounded_int("max_projects", max_projects, 1, 1000)
        max_entries = _validate_bounded_int("max_entries", max_entries, 1, 100000)
        scan_root = resolve_project_root(root_path if root_path is not None else Path.cwd())
        projects: list[JsonValue] = []
        entries_scanned = 0
        truncated = False
        stack: list[tuple[Path, int]] = [(scan_root, 0)]
        while stack:
            directory, depth = stack.pop()
            if (directory / "project.godot").is_file():
                meta = _read_metadata(directory)
                projects.append(
                    {
                        "path": str(directory),
                        "name": meta.name or directory.name,
                    }
                )
                if len(projects) >= max_projects:
                    truncated = True
                    break
                continue
            try:
                entries = sorted(os.scandir(directory), key=lambda entry: entry.name)
            except OSError:
                continue
            subdirs: list[Path] = []
            for entry in entries:
                entries_scanned += 1
                if entries_scanned > max_entries:
                    truncated = True
                    stack.clear()
                    break
                try:
                    if entry.is_symlink() or not entry.is_dir(follow_symlinks=False):
                        continue
                except OSError:
                    continue
                if _skip_dir(entry.name):
                    continue
                if depth < max_depth:
                    subdirs.append(Path(entry.path))
                else:
                    truncated = True
            stack.extend((subdir, depth + 1) for subdir in reversed(subdirs))
        return {
            "root_path": str(scan_root),
            "projects": projects,
            "count": len(projects),
            "truncated": truncated,
            "entries_scanned": entries_scanned,
        }

    async def get_project_info(
        self,
        project_path: str | None = None,
        *,
        refresh: bool = False,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        now = time.monotonic()
        if not refresh:
            cached = self._info_cache.get(root)
            if cached is not None and now - cached[0] < self._cache_ttl:
                cached_result = copy.deepcopy(cached[1])
                cached_result["cached"] = True
                return cached_result
        meta = _read_metadata(root)
        walk = walk_project_files(root, max_depth=4, max_entries=2000)
        counts = {"scripts": 0, "scenes": 0, "resources": 0, "shaders": 0}
        for path in walk.files:
            suffix = path.suffix.lower()
            if suffix == ".gd":
                counts["scripts"] += 1
            elif suffix in (".tscn", ".scn"):
                counts["scenes"] += 1
            elif suffix in (".tres", ".res"):
                counts["resources"] += 1
            elif suffix in (".gdshader", ".shader", ".gdshaderinc"):
                counts["shaders"] += 1
        top_level: list[JsonValue] = []
        try:
            root_entries = sorted(os.scandir(root), key=lambda entry: entry.name)
        except OSError:
            root_entries = []
        for entry in root_entries:
            if len(top_level) >= 100:
                break
            if entry.name.startswith("."):
                continue
            try:
                if entry.is_symlink():
                    continue
                kind = "dir" if entry.is_dir(follow_symlinks=False) else "file"
            except OSError:
                continue
            top_level.append({"name": entry.name, "type": kind})
        result: JsonObject = {
            "project_path": str(root),
            "name": meta.name or root.name,
            "config_version": meta.config_version,
            "main_scene": meta.main_scene,
            "features": list(meta.features),
            "godot_version": meta.godot_version,
            "structure": {
                "top_level": top_level,
                "file_count": len(walk.files),
                "script_count": counts["scripts"],
                "scene_count": counts["scenes"],
                "resource_count": counts["resources"],
                "shader_count": counts["shaders"],
                "truncated": walk.truncated,
                "scanned_entries": walk.entries_scanned,
            },
            "cached": False,
        }
        self._info_cache[root] = (now, copy.deepcopy(result))
        return result
