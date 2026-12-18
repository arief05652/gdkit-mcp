import fnmatch
import logging
import os
import re
import secrets
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path

from .config import Settings
from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject, JsonValue
from .output import MIN_OUTPUT_BYTES
from .paths import resolve_project_path, to_res_path
from .project import resolve_root, walk_project_files

_RESOURCE_KINDS: dict[str, str] = {
    ".tscn": "scene",
    ".scn": "scene",
    ".tres": "resource",
    ".res": "resource",
    ".gd": "script",
    ".gdshader": "shader",
    ".shader": "shader",
    ".gdshaderinc": "shader",
    ".theme": "theme",
    ".material": "material",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".webp": "image",
    ".svg": "image",
    ".bmp": "image",
    ".tga": "image",
    ".ogg": "audio",
    ".wav": "audio",
    ".mp3": "audio",
    ".ttf": "font",
    ".otf": "font",
}
_RESOURCE_EXTENSIONS = frozenset(_RESOURCE_KINDS)
ScriptInvalidator = Callable[[Path, str], Awaitable[None]]
FileDeletedCallback = Callable[[Path, str], Awaitable[None]]
logger = logging.getLogger(__name__)


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _bounded_int(name: str, value: object, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _invalid(f"{name} must be an integer")
    if value < minimum or value > maximum:
        raise _invalid(f"{name} must be between {minimum} and {maximum}, got {value}")
    return value


def _reject_csharp(path: Path, original: str) -> None:
    if path.suffix.lower() == ".cs":
        raise GdmcpError(
            ErrorCode.UNSUPPORTED_LANGUAGE,
            "C# files are not supported",
            hint=f"Only GDScript and Godot resource files are supported: {original}",
        )


def _create_temp_file(parent: Path, name: str) -> tuple[int, str]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for _ in range(10):
        candidate = parent / f".{name}.{secrets.token_hex(8)}.tmp"
        try:
            fd = os.open(candidate, flags, 0o666)
        except FileExistsError:
            continue
        return fd, str(candidate)
    raise OSError("could not create temporary file")


def _atomic_write(resolved: Path, content: bytes) -> int:
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise GdmcpError(
            ErrorCode.GODOT_ERROR,
            f"Cannot create directory for {resolved}: {exc}",
            hint="Check project directory permissions.",
        ) from exc
    tmp_path: str | None = None
    try:
        mode: int | None = None
        if resolved.exists():
            mode = stat.S_IMODE(resolved.stat().st_mode)
        fd, tmp_path = _create_temp_file(resolved.parent, resolved.name)
        try:
            if mode is not None:
                os.chmod(tmp_path, mode)
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
        except BaseException:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
        os.replace(tmp_path, resolved)
        tmp_path = None
    except OSError as exc:
        raise GdmcpError(
            ErrorCode.GODOT_ERROR,
            f"Failed to write file {resolved}: {exc}",
            hint="Check file permissions and try again.",
        ) from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    return len(content)


def atomic_write_text(resolved: Path, content: str) -> int:
    return _atomic_write(resolved, content.encode("utf-8"))


def atomic_write_bytes(resolved: Path, content: bytes) -> int:
    return _atomic_write(resolved, content)


class FileService:
    def __init__(
        self,
        settings: Settings,
        *,
        on_script_changed: ScriptInvalidator | None = None,
        on_file_deleted: FileDeletedCallback | None = None,
    ) -> None:
        self._settings = settings
        self._on_script_changed = on_script_changed
        self._on_file_deleted = on_file_deleted

    async def _notify_script_changed(self, root: Path, res_path: str) -> None:
        callback = self._on_script_changed
        if callback is None or not res_path.lower().endswith(".gd"):
            return
        try:
            await callback(root, res_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("script cache invalidation failed for %s: %s", res_path, exc)

    async def _notify_file_deleted(self, root: Path, res_path: str) -> None:
        callback = self._on_file_deleted
        if callback is None:
            return
        try:
            await callback(root, res_path)
        except Exception as exc:  # noqa: BLE001
            logger.debug("file deletion notification failed for %s: %s", res_path, exc)

    def _root(self, project_path: str | None) -> Path:
        return resolve_root(self._settings, project_path)

    def _resolve_file(
        self,
        root: Path,
        path: object,
        *,
        must_exist: bool,
    ) -> Path:
        if not isinstance(path, str) or not path:
            raise _invalid("File path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=must_exist,
            expect="file",
            deny_godot_dir=True,
        )
        _reject_csharp(resolved, path)
        return resolved

    async def read_file(
        self,
        path: str,
        project_path: str | None = None,
        *,
        offset: int = 1,
        limit: int = 400,
        max_bytes: int | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        resolved = self._resolve_file(root, path, must_exist=True)
        offset = _bounded_int("offset", offset, 1, 10_000_000)
        limit = _bounded_int("limit", limit, 1, 5000)
        cap = self._settings.max_output_bytes
        if max_bytes is not None:
            cap = min(_bounded_int("max_bytes", max_bytes, MIN_OUTPUT_BYTES, 10_000_000), cap)
        try:
            with open(resolved, "rb") as raw:  # noqa: ASYNC230
                head = raw.read(8192)
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot read file {path}: {exc}",
                hint="Check file permissions and try again.",
            ) from exc
        if b"\x00" in head:
            raise _invalid(
                f"Cannot read binary file as text: {path}",
                hint="Use Godot resource tools for binary files.",
            )
        selected: list[str] = []
        used = 0
        truncated = False
        has_more = False
        line_number = 0
        try:
            with open(  # noqa: ASYNC230
                resolved, "r", encoding="utf-8", errors="replace", newline=""
            ) as handle:
                for line in handle:
                    line_number += 1
                    if line_number < offset:
                        continue
                    if len(selected) >= limit:
                        has_more = True
                        break
                    size = len(line.encode("utf-8"))
                    if used + size > cap:
                        remaining = cap - used
                        if remaining > 0:
                            cut = line.encode("utf-8")[:remaining].decode("utf-8", errors="ignore")
                            if not cut and line:
                                cut = line[0]
                            selected.append(cut)
                            used += len(cut.encode("utf-8"))
                        truncated = True
                        has_more = True
                        break
                    selected.append(line)
                    used += size
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot read file {path}: {exc}",
                hint="Check file permissions and try again.",
            ) from exc
        end_line = offset + len(selected) - 1 if selected else None
        return {
            "path": to_res_path(root, resolved),
            "content": "".join(selected),
            "start_line": offset,
            "end_line": end_line,
            "lines": len(selected),
            "has_more": has_more,
            "truncated": truncated,
            "bytes": used,
        }

    async def write_file(
        self,
        path: str,
        content: str,
        project_path: str | None = None,
        *,
        overwrite: bool = True,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(content, str):
            raise _invalid("content must be a string")
        if "\x00" in content:
            raise _invalid("content must not contain NUL characters")
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        resolved = self._resolve_file(root, path, must_exist=False)
        if resolved.exists() and resolved.is_dir():
            raise _invalid(f"Path is a directory: {path}")
        existed = resolved.exists()
        if existed and not overwrite:
            raise _invalid(
                f"File already exists: {path}",
                hint="Pass overwrite=true to replace it.",
            )
        written = atomic_write_text(resolved, content)
        res_path = to_res_path(root, resolved)
        await self._notify_script_changed(root, res_path)
        return {
            "path": res_path,
            "bytes_written": written,
            "created": not existed,
        }

    async def edit_file(
        self,
        path: str,
        old_text: str,
        new_text: str,
        project_path: str | None = None,
        *,
        replace_all: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(old_text, str) or not old_text:
            raise _invalid("old_text must be a non-empty string")
        if not isinstance(new_text, str):
            raise _invalid("new_text must be a string")
        if "\x00" in old_text or "\x00" in new_text:
            raise _invalid("old_text and new_text must not contain NUL characters")
        if not isinstance(replace_all, bool):
            raise _invalid("replace_all must be a boolean")
        resolved = self._resolve_file(root, path, must_exist=True)
        try:
            with open(  # noqa: ASYNC230
                resolved, "r", encoding="utf-8", newline=""
            ) as handle:
                text = handle.read()
        except UnicodeDecodeError as exc:
            raise _invalid(f"File is not valid UTF-8 text: {path}") from exc
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot read file {path}: {exc}",
                hint="Check file permissions and try again.",
            ) from exc
        occurrences = text.count(old_text)
        if occurrences == 0:
            raise _invalid(
                "old_text was not found in the file",
                hint="Read the file first and copy the exact text.",
            )
        if not replace_all and occurrences != 1:
            raise _invalid(
                f"old_text occurs {occurrences} times",
                hint="Provide more context or pass replace_all=true.",
            )
        replacements = occurrences if replace_all else 1
        updated = (
            text.replace(old_text, new_text)
            if replace_all
            else text.replace(old_text, new_text, 1)
        )
        written = atomic_write_text(resolved, updated)
        res_path = to_res_path(root, resolved)
        await self._notify_script_changed(root, res_path)
        return {
            "path": res_path,
            "replacements": replacements,
            "bytes_written": written,
        }

    async def delete_file(
        self,
        path: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        resolved = self._resolve_file(root, path, must_exist=True)
        res_path = to_res_path(root, resolved)
        try:
            resolved.unlink()
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot delete file {path}: {exc}",
                hint="Check file permissions and try again.",
            ) from exc
        await self._notify_script_changed(root, res_path)
        await self._notify_file_deleted(root, res_path)
        return {"path": res_path, "deleted": True}

    async def move_file(
        self,
        path: str,
        destination: str,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(destination, str) or not destination:
            raise _invalid("Destination path must be a non-empty string")
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        source = self._resolve_file(root, path, must_exist=True)
        target = self._resolve_file(root, destination, must_exist=False)
        if source == target:
            raise _invalid(
                "Source and destination are the same file",
                hint="Pass a new file name or directory.",
            )
        if target.exists() and not overwrite:
            raise _invalid(
                f"Destination already exists: {destination}",
                hint="Pass overwrite=true to replace it.",
            )
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, target)
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot move file {path} to {destination}: {exc}",
                hint="Check file permissions and destination path.",
            ) from exc
        source_res = to_res_path(root, source)
        destination_res = to_res_path(root, target)
        await self._notify_script_changed(root, source_res)
        await self._notify_script_changed(root, destination_res)
        return {
            "source": source_res,
            "destination": destination_res,
            "moved": True,
        }

    async def search_project(
        self,
        query: str,
        project_path: str | None = None,
        *,
        glob: str | None = None,
        case_sensitive: bool = True,
        use_regex: bool = False,
        max_results: int = 100,
        max_files: int = 2000,
        max_file_bytes: int = 1_000_000,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(query, str) or not query:
            raise _invalid("query must be a non-empty string")
        if glob is not None and (not isinstance(glob, str) or not glob):
            raise _invalid("glob must be a non-empty string or null")
        if not isinstance(case_sensitive, bool) or not isinstance(use_regex, bool):
            raise _invalid("case_sensitive and use_regex must be booleans")
        max_results = _bounded_int("max_results", max_results, 1, 1000)
        max_files = _bounded_int("max_files", max_files, 1, 10000)
        max_file_bytes = _bounded_int("max_file_bytes", max_file_bytes, 1, 50_000_000)
        pattern: re.Pattern[str] | None = None
        if use_regex:
            flags = 0 if case_sensitive else re.IGNORECASE
            try:
                pattern = re.compile(query, flags)
            except re.error as exc:
                raise _invalid(f"Invalid regular expression: {exc}") from exc
        walk = walk_project_files(root, max_depth=10, max_entries=max_files * 2)
        matches: list[JsonValue] = []
        files_scanned = 0
        truncated = walk.truncated
        for file_path in walk.files:
            if files_scanned >= max_files:
                truncated = True
                break
            relative = file_path.relative_to(root).as_posix()
            if glob is not None and not (
                fnmatch.fnmatch(relative, glob) or fnmatch.fnmatch(file_path.name, glob)
            ):
                continue
            try:
                if file_path.stat().st_size > max_file_bytes:
                    truncated = True
                    continue
                with open(file_path, "rb") as raw:  # noqa: ASYNC230
                    head = raw.read(8192)
            except OSError:
                continue
            if b"\x00" in head:
                continue
            files_scanned += 1
            try:
                with open(  # noqa: ASYNC230
                    file_path, "r", encoding="utf-8", errors="replace", newline=""
                ) as handle:
                    lines = handle.readlines()
            except OSError:
                continue
            for line_number, raw_line in enumerate(lines, 1):
                line = raw_line.rstrip("\r\n")
                column = 0
                if pattern is not None:
                    match = pattern.search(line)
                    if match is not None:
                        column = match.start() + 1
                elif case_sensitive:
                    index = line.find(query)
                    if index != -1:
                        column = index + 1
                else:
                    index = line.lower().find(query.lower())
                    if index != -1:
                        column = index + 1
                if column == 0:
                    continue
                snippet = line[:500]
                matches.append(
                    {
                        "path": to_res_path(root, file_path),
                        "line": line_number,
                        "column": column,
                        "text": snippet,
                    }
                )
                if len(matches) >= max_results:
                    truncated = True
                    break
            if len(matches) >= max_results:
                break
        return {
            "query": query,
            "matches": matches,
            "count": len(matches),
            "truncated": truncated,
            "files_scanned": files_scanned,
        }

    async def list_resources(
        self,
        project_path: str | None = None,
        *,
        max_results: int = 500,
    ) -> JsonObject:
        root = self._root(project_path)
        max_results = _bounded_int("max_results", max_results, 1, 5000)
        walk = walk_project_files(
            root,
            max_depth=10,
            max_entries=10000,
            extensions=_RESOURCE_EXTENSIONS,
        )
        resources: list[JsonValue] = []
        truncated = walk.truncated or len(walk.files) > max_results
        for file_path in walk.files[:max_results]:
            suffix = file_path.suffix.lower()
            resources.append(
                {
                    "path": to_res_path(root, file_path),
                    "kind": _RESOURCE_KINDS.get(suffix, "resource"),
                }
            )
        return {
            "resources": resources,
            "count": len(resources),
            "truncated": truncated,
            "scanned_entries": walk.entries_scanned,
        }
