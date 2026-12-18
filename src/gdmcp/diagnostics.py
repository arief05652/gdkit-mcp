import math
import re
from typing import cast

from .config import MAX_TIMEOUT_SECONDS, Settings
from .errors import ErrorCode, GdmcpError
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path
from .process import run_command
from .project import require_project_root, resolve_root

_AT_LOCATION = re.compile(
    r"\((?P<path>res://[^()\s:]+):(?P<line>\d+)(?::(?P<column>\d+))?\)"
)
_BARE_LOCATION = re.compile(
    r"(?P<path>res://[^\s():]+):(?P<line>\d+)(?::(?P<column>\d+))?"
)
_DIRECT_LOCATION = re.compile(
    r"(?P<path>res://[^\s:()]+):(?P<line>\d+)(?::(?P<column>\d+))?\s*[-:]\s*(?P<message>.+)$"
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_SCRIPT_ERROR_PREFIX = "SCRIPT ERROR:"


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


def parse_diagnostics(output: str, fallback_path: str = "") -> list[JsonObject]:
    cleaned = _ANSI_ESCAPE.sub("", output)
    lines = cleaned.splitlines()
    diagnostics: list[JsonObject] = []
    for index, raw_line in enumerate(lines):
        line = raw_line.strip()
        if line.startswith(_SCRIPT_ERROR_PREFIX):
            message = line[len(_SCRIPT_ERROR_PREFIX) :].strip()
            location = None
            for next_line in lines[index + 1 : index + 4]:
                location = _AT_LOCATION.search(next_line)
                if location is not None:
                    break
            if location is None:
                for next_line in lines[index + 1 : index + 4]:
                    location = _BARE_LOCATION.search(next_line)
                    if location is not None:
                        break
            diagnostics.append(
                {
                    "file": location.group("path") if location else fallback_path,
                    "line": int(location.group("line")) if location else 1,
                    "column": int(location.group("column") or 1) if location else 1,
                    "message": message,
                    "severity": "error",
                }
            )
            continue
        match = _DIRECT_LOCATION.search(line)
        if match is not None and not line.startswith("at:"):
            diagnostics.append(
                {
                    "file": match.group("path"),
                    "line": int(match.group("line")),
                    "column": int(match.group("column") or 1),
                    "message": match.group("message").strip(),
                    "severity": "error",
                }
            )
    return diagnostics


class ScriptDiagnosticsService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _binary(self) -> tuple[str, str]:
        binary = resolve_godot_binary(self._settings.godot_bin)
        version = await detect_godot_version(binary, timeout=self._settings.request_timeout)
        return binary, version.display

    async def check_script(
        self,
        path: str,
        project_path: str | None = None,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(path, str) or not path or "\x00" in path:
            raise _invalid("path must be a non-empty string without NUL characters")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=True,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() != ".gd":
            raise _invalid(
                "Script diagnostics only support .gd files",
                hint="Pass a GDScript path like res://scripts/player.gd.",
            )
        res_path = to_res_path(root, resolved)
        run_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        binary, version = await self._binary()
        result = await run_command(
            [binary, "--headless", "--path", str(root), "--check-only", "--script", res_path],
            timeout=run_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        combined = result.stdout + "\n" + result.stderr
        diagnostics = parse_diagnostics(combined, res_path)
        has_script_error = _SCRIPT_ERROR_PREFIX in combined
        if has_script_error and not diagnostics:
            diagnostics.append(
                {
                    "file": res_path,
                    "line": 1,
                    "column": 1,
                    "message": "GDScript reported an error",
                    "severity": "error",
                }
            )
        return {
            "path": res_path,
            "ok": result.returncode == 0 and not diagnostics,
            "returncode": result.returncode,
            "diagnostics": cast(JsonValue, diagnostics),
            "stdout": result.stdout,
            "stderr": result.stderr,
            "godot_version": version,
        }
