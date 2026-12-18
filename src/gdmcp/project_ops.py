import math
import re
from pathlib import Path

from .config import MAX_TIMEOUT_SECONDS, Settings
from .errors import ErrorCode, GdmcpError
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject
from .paths import resolve_project_path, to_res_path
from .process import run_command
from .project import require_project_root, resolve_root

_PRESET_HEADER = re.compile(r"^\[preset\.(\d+)\]\s*$")
_PRESET_NAME = re.compile(r'^name\s*=\s*"((?:[^"\\]|\\.)*)"\s*$')


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _validate_timeout(value: float | None, default: float) -> float:
    timeout = default if value is None else value
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise _invalid("timeout must be a number")
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise _invalid(f"timeout must be finite and greater than 0, got {timeout!r}")
    if timeout > MAX_TIMEOUT_SECONDS:
        raise _invalid(
            f"timeout must not exceed {MAX_TIMEOUT_SECONDS:g} seconds, got {timeout!r}",
            hint="Timeout is in seconds; use 1.5 for 1500 ms.",
        )
    return timeout


def _export_preset_names(project_root: Path) -> list[str]:
    config_path = project_root / "export_presets.cfg"
    if not config_path.is_file():
        raise GdmcpError(
            ErrorCode.NOT_FOUND,
            "export_presets.cfg not found",
            hint="Create an export preset in the Godot editor first.",
        )
    names: list[str] = []
    current_is_preset = False
    for raw_line in config_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        header = _PRESET_HEADER.match(line)
        if header is not None:
            current_is_preset = True
            continue
        if line.startswith("["):
            current_is_preset = False
            continue
        if current_is_preset:
            match = _PRESET_NAME.match(line)
            if match is not None:
                names.append(match.group(1).replace('\\"', '"').replace("\\\\", "\\"))
    return names


class ProjectOpsService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _binary(self) -> tuple[str, str]:
        binary = resolve_godot_binary(self._settings.godot_bin)
        version = await detect_godot_version(binary, timeout=self._settings.request_timeout)
        return binary, version.display

    async def import_project(
        self,
        project_path: str | None = None,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        run_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        binary, version = await self._binary()
        result = await run_command(
            [binary, "--headless", "--path", str(root), "--import"],
            timeout=run_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        return {
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "project_path": str(root),
            "stdout": result.stdout,
            "stderr": result.stderr,
            "godot_version": version,
        }

    async def export_project(
        self,
        preset: str,
        output_path: str,
        project_path: str | None = None,
        *,
        debug: bool = False,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(preset, str) or not preset or "\x00" in preset:
            raise _invalid("preset must be a non-empty string without NUL characters")
        if not isinstance(output_path, str) or not output_path:
            raise _invalid("output_path must be a non-empty string")
        if not isinstance(debug, bool):
            raise _invalid("debug must be a boolean")
        resolved = resolve_project_path(
            root,
            output_path,
            must_exist=False,
            expect="file",
            deny_godot_dir=True,
        )
        run_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        presets = _export_preset_names(root)
        if preset not in presets:
            available = ", ".join(presets) if presets else "<none>"
            raise _invalid(
                f"Unknown export preset: {preset}",
                hint=f"Available presets: {available}. Create one in the Godot editor.",
            )
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot create export directory: {exc}",
                hint="Check project directory permissions.",
            ) from exc
        binary, version = await self._binary()
        flag = "--export-debug" if debug else "--export-release"
        result = await run_command(
            [binary, "--headless", "--path", str(root), flag, preset, str(resolved)],
            timeout=run_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        output_exists = resolved.is_file()
        size = resolved.stat().st_size if output_exists else 0
        return {
            "ok": result.returncode == 0 and output_exists,
            "returncode": result.returncode,
            "preset": preset,
            "debug": debug,
            "output_path": to_res_path(root, resolved),
            "absolute_path": str(resolved),
            "bytes": size,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "godot_version": version,
        }
