import asyncio
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from .config import Settings
from .errors import ErrorCode, GdmcpError
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path
from .process import ManagedProcess, ProcessManager, run_command
from .progress import ProgressCallback, report_progress
from .project import require_project_root, resolve_root, walk_project_files

ProcessKind = Literal["game", "editor"]
_CHECK_EXTENSIONS = frozenset({".gd"})
_SCENE_EXTENSIONS = frozenset({".tscn", ".scn"})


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


def _validate_kind(value: object, *, allow_all: bool = False) -> str:
    allowed = ("game", "editor", "all") if allow_all else ("game", "editor")
    if not isinstance(value, str) or value not in allowed:
        raise _invalid(f"process must be one of: {', '.join(allowed)}")
    return value


def _validate_quit_after(value: int | None) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise _invalid("quit_after must be a positive integer or null")
    return value


def _validate_user_args(value: Sequence[str] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("args must be a list of strings or null")
    result: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise _invalid(f"args[{index}] must be a string")
        if "\x00" in item:
            raise _invalid(f"args[{index}] must not contain NUL characters")
        result.append(item)
    return result


def _resolve_scene_arg(root: Path, scene: object) -> str:
    if not isinstance(scene, str) or not scene:
        raise _invalid("scene must be a non-empty string")
    resolved = resolve_project_path(
        root,
        scene,
        must_exist=False,
        expect="file",
        deny_godot_dir=True,
    )
    if resolved.suffix.lower() not in _SCENE_EXTENSIONS:
        allowed = ", ".join(sorted(_SCENE_EXTENSIONS))
        raise _invalid(
            f"Unsupported scene extension: {resolved.suffix or '<none>'}",
            hint=f"Allowed extensions: {allowed}.",
        )
    if not resolved.exists():
        raise GdmcpError(
            ErrorCode.NOT_FOUND,
            f"Path not found: {scene}",
            hint="Check the scene path and try again.",
        )
    return to_res_path(root, resolved)


class ProcessService:
    def __init__(
        self,
        settings: Settings,
        process_manager: ProcessManager | None = None,
    ) -> None:
        self._settings = settings
        self._processes = (
            process_manager
            if process_manager is not None
            else ProcessManager(
                max_output_bytes=settings.max_output_bytes,
                max_output_lines=settings.max_output_lines,
                grace=settings.kill_grace,
            )
        )

    @staticmethod
    def _key(root: Path, kind: str) -> str:
        return f"{kind}:{root}"

    async def _binary(self) -> tuple[str, str]:
        binary = resolve_godot_binary(self._settings.godot_bin)
        version = await detect_godot_version(binary, timeout=self._settings.request_timeout)
        return binary, version.display

    async def _start(self, kind: ProcessKind, project_path: str | None) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        binary, version = await self._binary()
        if kind == "editor":
            args = [binary, "--editor", "--path", str(root)]
        else:
            args = [binary, "--path", str(root)]
        process = await self._processes.start(
            self._key(root, kind),
            args,
            cwd=root,
        )
        return {
            "process": kind,
            "pid": process.pid,
            "running": process.is_running,
            "project_path": str(root),
            "binary": binary,
            "godot_version": version,
            "headless": None,
        }

    async def launch_editor(self, project_path: str | None = None) -> JsonObject:
        return await self._start("editor", project_path)

    async def run_project(
        self,
        project_path: str | None = None,
        *,
        headless: bool = False,
        scene: str | None = None,
        quit_after: int | None = None,
        args: Sequence[str] | None = None,
    ) -> JsonObject:
        if not isinstance(headless, bool):
            raise _invalid("headless must be a boolean")
        root = require_project_root(resolve_root(self._settings, project_path))
        scene_path = None if scene is None else _resolve_scene_arg(root, scene)
        quit_value = _validate_quit_after(quit_after)
        user_args = _validate_user_args(args)
        binary, version = await self._binary()
        command = [binary]
        if headless:
            command.append("--headless")
        command.extend(["--path", str(root)])
        if quit_value is not None:
            command.extend(["--quit-after", str(quit_value)])
        if scene_path is not None:
            command.append(scene_path)
        if user_args:
            command.append("--")
            command.extend(user_args)
        process = await self._processes.start(
            self._key(root, "game"),
            command,
            cwd=root,
        )
        return {
            "process": "game",
            "pid": process.pid,
            "running": process.is_running,
            "project_path": str(root),
            "binary": binary,
            "godot_version": version,
            "headless": headless,
        }

    async def run_scene(
        self,
        scene: str,
        project_path: str | None = None,
        *,
        headless: bool = False,
        quit_after: int | None = None,
        args: Sequence[str] | None = None,
    ) -> JsonObject:
        if not isinstance(scene, str) or not scene:
            raise _invalid("scene must be a non-empty string")
        return await self.run_project(
            project_path,
            headless=headless,
            scene=scene,
            quit_after=quit_after,
            args=args,
        )

    async def run_script(
        self,
        script_path: str,
        project_path: str | None = None,
        *,
        args: Sequence[str] | None = None,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(script_path, str) or not script_path:
            raise _invalid("script_path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            script_path,
            must_exist=True,
            expect="file",
            deny_godot_dir=True,
        )
        suffix = resolved.suffix.lower()
        if suffix == ".cs":
            raise GdmcpError(
                ErrorCode.UNSUPPORTED_LANGUAGE,
                "C# scripts are not supported",
                hint="Only GDScript (.gd) files are supported.",
            )
        if suffix != ".gd":
            raise _invalid(
                f"Unsupported script extension: {suffix or '<none>'}",
                hint="Only GDScript (.gd) files are supported.",
            )
        user_args = _validate_user_args(args)
        script_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        binary, version = await self._binary()
        res_script = to_res_path(root, resolved)
        command = [
            binary,
            "--headless",
            "--path",
            str(root),
            "--script",
            res_script,
        ]
        if user_args:
            command.append("--")
            command.extend(user_args)
        result = await run_command(
            command,
            timeout=script_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        return {
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "script_path": res_script,
            "stdout": result.stdout,
            "stderr": result.stderr,
            "godot_version": version,
        }

    async def stop_project(
        self,
        project_path: str | None = None,
        *,
        target: str = "game",
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        kind = _validate_kind(target, allow_all=True)
        kinds: tuple[str, ...] = ("game", "editor") if kind == "all" else (kind,)
        stopped: list[JsonValue] = []
        for item in kinds:
            process = self._processes.get(self._key(root, item))
            if process is None:
                if kind == "all":
                    continue
                raise GdmcpError(
                    ErrorCode.NOT_FOUND,
                    f"No {item} process has been started for this project",
                    hint="Start it with launch_editor or run_project first.",
                )
            pid = process.pid
            returncode = await process.stop(grace=self._settings.kill_grace)
            entry: JsonObject = {"process": item, "pid": pid, "returncode": returncode}
            stopped.append(entry)
        if not stopped:
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                "No editor or game process has been started for this project",
                hint="Start one with launch_editor or run_project first.",
            )
        return {"project_path": str(root), "stopped": stopped}

    def _require_process(self, root: Path, kind: str) -> ManagedProcess:
        process = self._processes.get(self._key(root, kind))
        if process is None:
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"No {kind} process has been started for this project",
                hint="Start it with launch_editor or run_project first.",
            )
        return process

    @staticmethod
    def _output_result(
        process: ManagedProcess,
        page_data: JsonObject,
        *,
        project_path: Path,
        kind: str,
    ) -> JsonObject:
        result = dict(page_data)
        result.update(
            {
                "process": kind,
                "project_path": str(project_path),
                "pid": process.pid,
                "running": process.is_running,
                "returncode": process.returncode,
            }
        )
        return result

    async def get_debug_output(
        self,
        project_path: str | None = None,
        *,
        cursor: int = 0,
        max_bytes: int | None = None,
        process: str = "game",
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        kind = _validate_kind(process)
        proc = self._require_process(root, kind)
        page = proc.buffer.read(cursor, max_bytes=max_bytes)
        return self._output_result(proc, page.to_dict(), project_path=root, kind=kind)

    async def wait_for_output(
        self,
        project_path: str | None = None,
        *,
        cursor: int = 0,
        pattern: str | None = None,
        timeout: float | None = None,
        max_bytes: int | None = None,
        process: str = "game",
        progress: ProgressCallback | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        kind = _validate_kind(process)
        if pattern is not None and (not isinstance(pattern, str) or not pattern):
            raise _invalid("pattern must be a non-empty string or null")
        wait_timeout = _validate_timeout(timeout, 10.0)
        proc = self._require_process(root, kind)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait_timeout
        last_reported = -1.0
        await report_progress(progress, 0.0, wait_timeout, "Waiting for output")
        while True:
            scan_cursor = cursor
            current_data: JsonObject = {}
            while True:
                page = proc.buffer.read(scan_cursor, max_bytes=max_bytes)
                data = page.to_dict()
                if not current_data:
                    current_data = data
                matched = (
                    bool(page.entries)
                    if pattern is None
                    else any(pattern in entry.text for entry in page.entries)
                )
                if matched:
                    result = self._output_result(proc, data, project_path=root, kind=kind)
                    result.update(
                        {
                            "matched": True,
                            "timed_out": False,
                            "process_exited": not proc.is_running,
                        }
                    )
                    await report_progress(
                        progress, wait_timeout, wait_timeout, "Output matched"
                    )
                    return result
                if page.has_more:
                    scan_cursor = page.cursor
                    continue
                break
            if not proc.is_running:
                result = self._output_result(proc, current_data, project_path=root, kind=kind)
                result.update({"matched": False, "timed_out": False, "process_exited": True})
                return result
            remaining = deadline - loop.time()
            if remaining <= 0:
                result = self._output_result(proc, current_data, project_path=root, kind=kind)
                result.update({"matched": False, "timed_out": True, "process_exited": False})
                await report_progress(progress, wait_timeout, wait_timeout, "Timed out")
                return result
            elapsed = wait_timeout - remaining
            if elapsed - last_reported >= 0.25:
                await report_progress(progress, elapsed, wait_timeout, "Waiting for output")
                last_reported = elapsed
            await asyncio.sleep(min(0.05, remaining))

    async def _check_script(
        self,
        root: Path,
        binary: str,
        script: Path,
        timeout: float,
    ) -> tuple[int, str, str]:
        result = await run_command(
            [
                binary,
                "--headless",
                "--path",
                str(root),
                "--check-only",
                "--script",
                to_res_path(root, script),
            ],
            timeout=timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        return result.returncode, result.stdout, result.stderr

    async def run_headless_check(
        self,
        project_path: str | None = None,
        *,
        script_path: str | None = None,
        timeout: float | None = None,
        progress: ProgressCallback | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        binary, version = await self._binary()
        check_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        scripts: list[Path] = []
        single_label: str | None = None
        truncated_walk = False
        if script_path is not None:
            if not isinstance(script_path, str) or not script_path:
                raise _invalid("script_path must be a non-empty string or null")
            resolved = resolve_project_path(
                root,
                script_path,
                must_exist=True,
                expect="file",
                deny_godot_dir=True,
            )
            if resolved.suffix.lower() == ".cs":
                raise GdmcpError(
                    ErrorCode.UNSUPPORTED_LANGUAGE,
                    "C# scripts are not supported",
                    hint="Only GDScript (.gd) files are supported.",
                )
            if resolved.suffix.lower() != ".gd":
                raise _invalid(
                    f"Unsupported script extension: {resolved.suffix or '<none>'}",
                    hint="Only GDScript (.gd) files are supported.",
                )
            scripts.append(resolved)
            single_label = to_res_path(root, resolved)
        else:
            walk = walk_project_files(
                root,
                max_depth=10,
                max_entries=5000,
                extensions=_CHECK_EXTENSIONS,
            )
            scripts = list(walk.files)
            truncated_walk = walk.truncated
        total = len(scripts)
        checked = 0
        if total == 0:
            await report_progress(progress, 1.0, 1.0, "No GDScript files to check")
        for script in scripts:
            label = to_res_path(root, script)
            await report_progress(progress, float(checked), float(total), f"Checking {label}")
            returncode, stdout, stderr = await self._check_script(
                root,
                binary,
                script,
                check_timeout,
            )
            checked += 1
            await report_progress(progress, float(checked), float(total), f"Checked {label}")
            if returncode != 0:
                return {
                    "ok": False,
                    "returncode": returncode,
                    "script_path": single_label,
                    "failed_script": label,
                    "scripts_checked": checked,
                    "stdout": stdout,
                    "stderr": stderr,
                    "godot_version": version,
                    "truncated": truncated_walk,
                }
        return {
            "ok": True,
            "returncode": 0,
            "script_path": single_label,
            "failed_script": None,
            "scripts_checked": checked,
            "stdout": "",
            "stderr": "",
            "godot_version": version,
            "truncated": truncated_walk,
        }

    def process_status(self, project_path: str | None = None) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        statuses: JsonObject = {}
        for kind in ("game", "editor"):
            proc = self._processes.get(self._key(root, kind))
            if proc is None:
                statuses[kind] = {"running": False, "pid": None, "returncode": None}
            else:
                statuses[kind] = {
                    "running": proc.is_running,
                    "pid": proc.pid,
                    "returncode": proc.returncode,
                }
        return {"project_path": str(root), "processes": statuses}

    async def close(self) -> None:
        await self._processes.stop_all(grace=self._settings.kill_grace)
