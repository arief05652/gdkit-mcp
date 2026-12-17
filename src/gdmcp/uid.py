import json
import math
import re
from pathlib import Path
from typing import cast

from .config import Settings
from .daemon import DaemonBackend
from .errors import ErrorCode, GdmcpError
from .files import atomic_write_text
from .godot import GodotVersion, detect_godot_version, resolve_godot_binary
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path
from .process import run_command
from .project import require_project_root, resolve_root, walk_project_files

_UID_HEADER_RE = re.compile(r'\buid="(uid://[^"]+)"')
_UID_SIDECAR_EXTENSIONS = frozenset({".gd", ".gdshader", ".shader", ".gdshaderinc"})
_UID_EMBEDDED_EXTENSIONS = frozenset({".tscn", ".tres"})
_UID_SCAN_EXTENSIONS = _UID_SIDECAR_EXTENSIONS | _UID_EMBEDDED_EXTENSIONS
_UID_GEN_SCRIPT = Path(__file__).resolve().parent / "uid_gen.gd"
_UID_MARKER = "GDMCP_UIDS:"


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _validate_timeout(value: float | None, default: float) -> float:
    timeout = default if value is None else value
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise _invalid("timeout must be a number")
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise _invalid(f"timeout must be finite and greater than 0, got {timeout!r}")
    return timeout


def _json_list(items: list[str]) -> list[JsonValue]:
    return list(items)


def _sidecar_uid(path: Path) -> str | None:
    sidecar = path.with_name(path.name + ".uid")
    try:
        text = sidecar.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return text if text.startswith("uid://") else None


def _embedded_uid(path: Path) -> str | None:
    try:
        with open(path, "rb") as handle:
            head = handle.read(2048)
    except OSError:
        return None
    match = _UID_HEADER_RE.search(head.decode("utf-8", errors="ignore"))
    return match.group(1) if match is not None else None


def _file_uid(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix in _UID_SIDECAR_EXTENSIONS:
        return _sidecar_uid(path)
    if suffix in _UID_EMBEDDED_EXTENSIONS:
        return _embedded_uid(path)
    return _embedded_uid(path) or _sidecar_uid(path)


def _insert_uid_header(path: Path, uid: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return False
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        stripped = line.lstrip("\ufeff")
        if not stripped.startswith(("[gd_scene", "[gd_resource")):
            continue
        body = line.rstrip("\r\n")
        ending = line[len(body) :]
        closing = body.rfind("]")
        if closing == -1:
            return False
        lines[index] = body[:closing] + f' uid="{uid}"' + body[closing:] + ending
        atomic_write_text(path, "".join(lines))
        return True
    return False


class UidService:
    def __init__(self, settings: Settings, manager: DaemonBackend) -> None:
        self._settings = settings
        self._manager = manager

    def _root(self, project_path: str | None) -> Path:
        return resolve_root(self._settings, project_path)

    async def _require_uid_version(self) -> tuple[str, GodotVersion]:
        binary = resolve_godot_binary(self._settings.godot_bin)
        version = await detect_godot_version(binary, timeout=self._settings.request_timeout)
        if version.major != 4 or version.minor < 4:
            raise GdmcpError(
                ErrorCode.UNSUPPORTED_VERSION,
                f"UID tools require Godot 4.4+, found {version.display}",
                hint="Set GODOT_BIN to a Godot 4.4 or newer editor binary.",
            )
        return binary, version

    async def get_uid(self, path: str, project_path: str | None = None) -> JsonObject:
        root = require_project_root(self._root(project_path))
        _, version = await self._require_uid_version()
        if not isinstance(path, str) or not path:
            raise _invalid("File path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=True,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() == ".cs":
            raise GdmcpError(
                ErrorCode.UNSUPPORTED_LANGUAGE,
                "C# files are not supported",
                hint="Only GDScript and Godot resource files are supported.",
            )
        res_path = to_res_path(root, resolved)
        result = await self._manager.request(root, "get_uid", {"path": res_path})
        uid = result.get("uid")
        if isinstance(uid, str) and uid.startswith("uid://"):
            return {
                "path": res_path,
                "uid": uid,
                "godot_version": version.display,
            }
        fallback = _file_uid(resolved)
        return {
            "path": res_path,
            "uid": fallback,
            "godot_version": version.display,
        }

    def _missing_uid_files(
        self, root: Path
    ) -> tuple[list[str], list[tuple[Path, str]], bool]:
        walk = walk_project_files(
            root,
            max_depth=10,
            max_entries=5000,
            extensions=_UID_SCAN_EXTENSIONS,
        )
        missing: list[str] = []
        embedded: list[tuple[Path, str]] = []
        for path in walk.files:
            if _file_uid(path) is not None:
                continue
            res_path = to_res_path(root, path)
            missing.append(res_path)
            if path.suffix.lower() in _UID_EMBEDDED_EXTENSIONS:
                embedded.append((path, res_path))
        return missing, embedded, walk.truncated

    async def _generate_uids(
        self,
        root: Path,
        binary: str,
        count: int,
        timeout: float,
    ) -> list[str]:
        if count <= 0:
            return []
        if not _UID_GEN_SCRIPT.is_file():
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"UID helper script not found: {_UID_GEN_SCRIPT}",
                hint="Reinstall gdmcp.",
            )
        result = await run_command(
            [
                binary,
                "--headless",
                "--path",
                str(root),
                "--script",
                str(_UID_GEN_SCRIPT),
                "--",
                str(count),
            ],
            timeout=timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or "no output"
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Failed to generate UIDs with exit code {result.returncode}: {detail}",
                hint="Check the Godot binary and project.godot.",
            )
        for line in reversed(result.stdout.splitlines()):
            if not line.startswith(_UID_MARKER):
                continue
            try:
                parsed: object = json.loads(line[len(_UID_MARKER) :])
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, list):
                continue
            raw_items = cast(list[object], parsed)
            uids: list[str] = []
            for item in raw_items:
                if not isinstance(item, str) or not item.startswith("uid://"):
                    uids = []
                    break
                uids.append(item)
            if len(uids) >= count:
                return uids[:count]
        raise GdmcpError(
            ErrorCode.GODOT_ERROR,
            "Godot UID helper returned no usable UIDs",
            hint="Check the Godot binary and project.godot.",
        )

    async def update_project_uids(
        self,
        project_path: str | None = None,
        *,
        dry_run: bool = True,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(self._root(project_path))
        if not isinstance(dry_run, bool):
            raise _invalid("dry_run must be a boolean")
        binary, version = await self._require_uid_version()
        update_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        before, embedded, scan_truncated = self._missing_uid_files(root)
        if dry_run:
            return {
                "dry_run": True,
                "project_path": str(root),
                "missing_uids": _json_list(before),
                "count": len(before),
                "truncated": scan_truncated,
                "godot_version": version.display,
            }
        uids = await self._generate_uids(root, binary, len(embedded), update_timeout)
        for (path, _res_path), uid in zip(embedded, uids, strict=True):
            _insert_uid_header(path, uid)
        result = await run_command(
            [binary, "--headless", "--path", str(root), "--import"],
            timeout=update_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        after, _, after_truncated = self._missing_uid_files(root)
        after_set = set(after)
        updated = [item for item in before if item not in after_set]
        return {
            "dry_run": False,
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "project_path": str(root),
            "missing_uids_before": _json_list(before),
            "missing_uids_after": _json_list(after),
            "updated": _json_list(updated),
            "updated_count": len(updated),
            "truncated": scan_truncated or after_truncated,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "godot_version": version.display,
        }
