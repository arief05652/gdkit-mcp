import asyncio
import json
import math
import os
import secrets
import socket
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from .config import MAX_TIMEOUT_SECONDS, Settings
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
_BRIDGE_SCRIPT = Path(__file__).resolve().parent / "bridge.gd"
_BRIDGE_RES_PATH = "res://.godot/gdmcp/game_bridge.gd"
_MAX_BRIDGE_MESSAGE_BYTES = 16 * 1024 * 1024
_MOUSE_BUTTONS = frozenset(
    {
        "left",
        "right",
        "middle",
        "wheel_up",
        "wheel_down",
        "wheel_left",
        "wheel_right",
        "xbutton1",
        "xbutton2",
    }
)
_INPUT_EVENT_TYPES = frozenset({"action", "key", "mouse_motion", "mouse_button"})


@dataclass(frozen=True, slots=True)
class _BridgeInfo:
    port: int
    token: str


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _bridge_error(error: object) -> GdmcpError:
    if not isinstance(error, dict):
        return GdmcpError(ErrorCode.GODOT_ERROR, "Game bridge returned a malformed error")
    mapping = cast(dict[str, object], error)
    code_raw = mapping.get("code")
    code = ErrorCode.GODOT_ERROR
    if isinstance(code_raw, str):
        try:
            code = ErrorCode(code_raw)
        except ValueError:
            code = ErrorCode.GODOT_ERROR
    message_raw = mapping.get("message")
    message = (
        message_raw
        if isinstance(message_raw, str) and message_raw
        else "Game bridge request failed"
    )
    hint_raw = mapping.get("hint")
    hint = hint_raw if isinstance(hint_raw, str) and hint_raw else None
    return GdmcpError(code, message, hint=hint)


def _is_number(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _number_pair(value: object, label: str) -> list[JsonValue]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence) or len(value) != 2:
        raise _invalid(f"{label} must be a list of two numbers")
    first, second = value[0], value[1]
    if not _is_number(first) or not _is_number(second):
        raise _invalid(f"{label} must be a list of two numbers")
    result: list[JsonValue] = [float(cast(float, first)), float(cast(float, second))]
    return result


def _optional_bool(item: Mapping[str, object], name: str, default: bool) -> bool:
    if name not in item:
        return default
    value = item[name]
    if not isinstance(value, bool):
        raise _invalid(f"{name} must be a boolean")
    return value


def _validate_input_events(events: object) -> list[JsonValue]:
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise _invalid("events must be a list of input events")
    if not events:
        raise _invalid("events must not be empty")
    if len(events) > 1000:
        raise _invalid("events must contain at most 1000 entries")
    normalized: list[JsonValue] = []
    for index, raw in enumerate(events):
        if not isinstance(raw, Mapping):
            raise _invalid(f"events[{index}] must be an object")
        item = raw
        kind = item.get("type")
        if not isinstance(kind, str) or kind not in _INPUT_EVENT_TYPES:
            raise _invalid(
                f"Unsupported input event type in events[{index}]",
                hint="Use action, key, mouse_motion, or mouse_button.",
            )
        if kind == "action":
            action = item.get("action")
            if not isinstance(action, str) or not action or "\x00" in action:
                raise _invalid(f"events[{index}].action must be a non-empty string")
            event: JsonObject = {
                "type": "action",
                "action": action,
                "pressed": _optional_bool(item, "pressed", True),
            }
            if "strength" in item:
                strength = item["strength"]
                if not _is_number(strength) or not 0.0 <= float(cast(float, strength)) <= 1.0:
                    raise _invalid(f"events[{index}].strength must be between 0 and 1")
                event["strength"] = float(cast(float, strength))
            normalized.append(event)
        elif kind == "key":
            key = item.get("key")
            if not isinstance(key, str) or not key or "\x00" in key:
                hint = (
                    "Use 'key' (string), not 'keycode', for example "
                    '{"type":"key","key":"Right","pressed":true}.'
                    if "keycode" in item
                    else 'Use {"type":"key","key":"Right","pressed":true|false}.'
                )
                raise _invalid(f"events[{index}].key must be a non-empty string", hint=hint)
            normalized.append(
                {
                    "type": "key",
                    "key": key,
                    "pressed": _optional_bool(item, "pressed", True),
                }
            )
        elif kind == "mouse_motion":
            position = _number_pair(item.get("position"), f"events[{index}].position")
            relative_raw = item.get("relative", [0.0, 0.0])
            relative = _number_pair(relative_raw, f"events[{index}].relative")
            normalized.append(
                {
                    "type": "mouse_motion",
                    "position": position,
                    "relative": relative,
                }
            )
        else:
            position = _number_pair(item.get("position"), f"events[{index}].position")
            button = item.get("button", "left")
            if isinstance(button, bool):
                raise _invalid(f"events[{index}].button must be a positive integer or button name")
            if isinstance(button, (int, float)):
                if not _is_number(button) or int(button) <= 0:
                    raise _invalid(f"events[{index}].button must be positive")
                button_value: JsonValue = int(button)
            elif isinstance(button, str) and button.lower() in _MOUSE_BUTTONS:
                button_value = button.lower()
            else:
                raise _invalid(
                    f"Unknown mouse button in events[{index}]",
                    hint="Use left, right, middle, wheel_up, wheel_down, or a positive integer.",
                )
            event = {
                "type": "mouse_button",
                "position": position,
                "button": button_value,
                "pressed": _optional_bool(item, "pressed", True),
            }
            if "double_click" in item:
                event["double_click"] = _optional_bool(item, "double_click", False)
            normalized.append(event)
    return normalized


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


def _validate_property_names(value: object) -> list[JsonValue]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("properties must be a list of property names or null")
    names: list[JsonValue] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item or "\x00" in item:
            raise _invalid(f"properties[{index}] must be a non-empty string without NUL characters")
        names.append(item)
    return names


def _validate_expression(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise _invalid("expression must be a non-empty string without NUL characters")
    if len(value) > 4000:
        raise _invalid("expression must be at most 4000 characters")
    return value


def _validate_eval_args(value: object) -> list[JsonValue]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise _invalid("args must be a list of JSON values or null")
    if len(value) > 100:
        raise _invalid("args must contain at most 100 entries")
    result: list[JsonValue] = []
    for index, item in enumerate(value):
        try:
            json.dumps(item, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise _invalid(f"args[{index}] is not JSON-serializable: {exc}") from exc
        result.append(cast(JsonValue, item))
    return result


def _validate_interval(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid("interval must be a number")
    interval = float(value)
    if not math.isfinite(interval) or interval <= 0:
        raise _invalid(f"interval must be finite and greater than 0, got {interval!r}")
    return interval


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
        self._bridges: dict[Path, _BridgeInfo] = {}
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

    def _prepare_bridge(self, root: Path) -> tuple[int, str]:
        if not _BRIDGE_SCRIPT.is_file():
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Game bridge script not found: {_BRIDGE_SCRIPT}",
                hint="Reinstall gdmcp.",
            )
        target = root / ".godot" / "gdmcp" / "game_bridge.gd"
        try:
            content = _BRIDGE_SCRIPT.read_text(encoding="utf-8")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="")
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Failed to prepare game bridge: {exc}",
                hint="Check project directory permissions.",
            ) from exc
        return _free_port(), secrets.token_urlsafe(32)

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
        bridge_port, bridge_token = self._prepare_bridge(root)
        self._bridges.pop(root, None)
        command = [binary]
        if headless:
            command.append("--headless")
        command.extend(["--path", str(root)])
        if quit_value is not None:
            command.extend(["--quit-after", str(quit_value)])
        command.extend(["--script", _BRIDGE_RES_PATH])
        if user_args:
            command.append("--")
            command.extend(user_args)
        env = dict(os.environ)
        env["GDMCP_BRIDGE_PORT"] = str(bridge_port)
        env["GDMCP_BRIDGE_TOKEN"] = bridge_token
        env["GDMCP_BRIDGE_SCENE"] = scene_path or ""
        process = await self._processes.start(
            self._key(root, "game"),
            command,
            cwd=root,
            env=env,
        )
        self._bridges[root] = _BridgeInfo(port=bridge_port, token=bridge_token)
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
        headless: bool = True,
        audio_driver: str | None = None,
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
        if not isinstance(headless, bool):
            raise _invalid("headless must be a boolean")
        if audio_driver is not None:
            if (
                not isinstance(audio_driver, str)
                or not audio_driver.strip()
                or "\x00" in audio_driver
            ):
                raise _invalid("audio_driver must be a non-empty string or null")
            audio_driver = audio_driver.strip()
        user_args = _validate_user_args(args)
        script_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        binary, version = await self._binary()
        res_script = to_res_path(root, resolved)
        command = [binary]
        if headless:
            command.append("--headless")
        command.extend(["--path", str(root), "--script", res_script])
        if audio_driver is not None:
            command.extend(["--audio-driver", audio_driver])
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
            "headless": headless,
            "audio_driver": audio_driver,
        }

    @staticmethod
    def _tail(process: ManagedProcess) -> str:
        page = process.buffer.read(0)
        return "\n".join(entry.text for entry in page.entries)[-2000:]

    def _require_bridge(self, root: Path) -> tuple[ManagedProcess, _BridgeInfo]:
        process = self._require_process(root, "game")
        if not process.is_running:
            tail = self._tail(process)
            detail = f": {tail}" if tail else ""
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Game process is not running{detail}",
                hint="Start it with run_project or run_scene.",
            )
        info = self._bridges.get(root)
        if info is None:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                "Game process has no input bridge",
                hint="Restart the game with run_project or run_scene.",
            )
        return process, info

    async def _bridge_request(
        self,
        root: Path,
        method: str,
        params: JsonObject,
        *,
        timeout: float | None = None,
    ) -> JsonObject:
        process, info = self._require_bridge(root)
        loop = asyncio.get_running_loop()
        request_timeout = self._settings.request_timeout if timeout is None else timeout
        deadline = loop.time() + request_timeout
        last_error = "connection refused"
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None
        while loop.time() < deadline:
            if not process.is_running:
                tail = self._tail(process)
                detail = f": {tail}" if tail else ""
                raise GdmcpError(
                    ErrorCode.PROCESS_ERROR,
                    f"Game process exited before bridge request{detail}",
                    hint="Check get_debug_output for game errors.",
                )
            remaining = deadline - loop.time()
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        "127.0.0.1",
                        info.port,
                        limit=_MAX_BRIDGE_MESSAGE_BYTES,
                    ),
                    timeout=min(0.5, max(0.05, remaining)),
                )
                break
            except (OSError, TimeoutError) as exc:
                last_error = str(exc)
                await asyncio.sleep(0.05)
        if reader is None or writer is None:
            raise GdmcpError(
                ErrorCode.TIMEOUT,
                f"Game bridge did not accept connection within {request_timeout}s: {last_error}",
                hint="Wait for the game to start or check its output.",
            )
        active_reader = reader
        active_writer = writer
        try:
            payload: JsonObject = {
                "id": 1,
                "token": info.token,
                "method": method,
                "params": params,
            }
            line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
            active_writer.write(line.encode("utf-8"))
            await active_writer.drain()
            remaining = max(0.05, deadline - loop.time())
            raw = await asyncio.wait_for(active_reader.readline(), timeout=remaining)
        except TimeoutError as exc:
            raise GdmcpError(
                ErrorCode.TIMEOUT,
                f"Game bridge request {method!r} timed out after {request_timeout}s",
                hint="Check the game process state and output.",
            ) from exc
        except (ConnectionError, OSError, RuntimeError) as exc:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Game bridge request {method!r} failed: {exc}",
                hint="Check the game process state.",
            ) from exc
        finally:
            active_writer.close()
            try:
                await active_writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        if not raw:
            tail = self._tail(process)
            detail = f": {tail}" if tail else ""
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Game bridge closed connection during {method!r}{detail}",
                hint="Check get_debug_output for game errors.",
            )
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                f"Invalid JSON from game bridge: {exc}",
            ) from exc
        if not isinstance(decoded, dict):
            raise GdmcpError(ErrorCode.PROCESS_ERROR, "Game bridge response is not an object")
        response = cast(dict[str, object], decoded)
        if response.get("ok") is True:
            result = response.get("result", {})
            if not isinstance(result, dict):
                raise GdmcpError(
                    ErrorCode.PROCESS_ERROR,
                    "Game bridge returned a non-object result",
                )
            return cast(JsonObject, result)
        raise _bridge_error(response.get("error"))

    async def send_input(
        self,
        events: Sequence[Mapping[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        normalized = _validate_input_events(events)
        result = await self._bridge_request(root, "input", {"events": normalized})
        sent_raw = result.get("sent", len(normalized))
        sent = int(cast(float, sent_raw)) if _is_number(sent_raw) else len(normalized)
        return {"sent": sent, "process": "game"}

    async def take_screenshot(
        self,
        project_path: str | None = None,
        *,
        path: str | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if path is None:
            filename = f"screenshot-{int(time.time() * 1000)}.png"
            res_path = f"res://.godot/gdmcp/screenshots/{filename}"
            absolute = root / ".godot" / "gdmcp" / "screenshots" / filename
        else:
            if not isinstance(path, str) or not path:
                raise _invalid("path must be a non-empty string or null")
            resolved = resolve_project_path(
                root,
                path,
                must_exist=False,
                expect="file",
                deny_godot_dir=True,
            )
            if resolved.suffix.lower() != ".png":
                raise _invalid(
                    "Screenshot path must end with .png",
                    hint="Pass a path like screenshots/game.png.",
                )
            res_path = to_res_path(root, resolved)
            absolute = resolved
        result = await self._bridge_request(root, "screenshot", {"path": res_path})
        width = result.get("width")
        height = result.get("height")
        size_raw = result.get("bytes")
        if not _is_number(width) or not _is_number(height) or not _is_number(size_raw):
            raise GdmcpError(
                ErrorCode.PROCESS_ERROR,
                "Game bridge returned an invalid screenshot result",
            )
        return {
            "path": res_path,
            "absolute_path": str(absolute),
            "width": int(cast(float, width)),
            "height": int(cast(float, height)),
            "bytes": int(cast(float, size_raw)),
        }

    async def get_game_tree(
        self,
        project_path: str | None = None,
        *,
        include_properties: bool = True,
        node_path: str | None = None,
        properties: Sequence[str] | None = None,
        max_depth: int = 32,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(include_properties, bool):
            raise _invalid("include_properties must be a boolean")
        if isinstance(max_depth, bool) or not isinstance(max_depth, int) or not 1 <= max_depth <= 128:
            raise _invalid("max_depth must be an integer between 1 and 128")
        params: JsonObject = {
            "include_properties": include_properties,
            "max_depth": max_depth,
        }
        if node_path is not None:
            if not isinstance(node_path, str) or not node_path or "\x00" in node_path:
                raise _invalid("node_path must be a non-empty string or null")
            params["node_path"] = node_path
        if properties is not None:
            params["properties"] = _validate_property_names(properties)
        result = await self._bridge_request(root, "get_scene_tree", params)
        scene_path = result.get("scene_path")
        root_data = result.get("root")
        if not isinstance(scene_path, str) or not isinstance(root_data, dict):
            raise GdmcpError(ErrorCode.PROCESS_ERROR, "Game bridge returned an invalid scene tree")
        return {"scene_path": scene_path, "root": root_data}

    async def get_node_info(
        self,
        node_path: str = ".",
        project_path: str | None = None,
        *,
        properties: Sequence[str] | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(node_path, str) or not node_path or "\x00" in node_path:
            raise _invalid("node_path must be a non-empty string")
        params: JsonObject = {"node_path": node_path}
        if properties is not None:
            params["properties"] = _validate_property_names(properties)
        return await self._bridge_request(root, "get_node_info", params)

    async def get_ui_elements(
        self,
        project_path: str | None = None,
        *,
        visible_only: bool = False,
        max_results: int = 500,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(visible_only, bool):
            raise _invalid("visible_only must be a boolean")
        if isinstance(max_results, bool) or not isinstance(max_results, int) or not 1 <= max_results <= 5000:
            raise _invalid("max_results must be an integer between 1 and 5000")
        return await self._bridge_request(
            root,
            "get_ui_elements",
            {"visible_only": visible_only, "max_results": max_results},
        )

    async def get_game_state(self, project_path: str | None = None) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        return await self._bridge_request(root, "get_state", {})

    async def eval_game(
        self,
        expression: str,
        project_path: str | None = None,
        *,
        node_path: str = ".",
        args: Sequence[object] | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        expression_text = _validate_expression(expression)
        if not isinstance(node_path, str) or not node_path or "\x00" in node_path:
            raise _invalid("node_path must be a non-empty string")
        params: JsonObject = {
            "expression": expression_text,
            "node_path": node_path,
            "args": [] if args is None else _validate_eval_args(args),
        }
        return await self._bridge_request(root, "eval", params)

    async def wait_for_condition(
        self,
        expression: str,
        project_path: str | None = None,
        *,
        node_path: str = ".",
        timeout: float | None = None,
        interval: float = 0.1,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        expression_text = _validate_expression(expression)
        if not isinstance(node_path, str) or not node_path or "\x00" in node_path:
            raise _invalid("node_path must be a non-empty string")
        wait_timeout = _validate_timeout(timeout, 10.0)
        wait_interval = _validate_interval(interval)
        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + wait_timeout
        attempts = 0
        last_value: JsonValue = None
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                return {
                    "expression": expression_text,
                    "matched": False,
                    "timed_out": True,
                    "value": last_value,
                    "attempts": attempts,
                    "elapsed_seconds": loop.time() - started,
                }
            attempts += 1
            result = await self._bridge_request(
                root,
                "eval",
                {"expression": expression_text, "node_path": node_path, "args": []},
                timeout=max(0.05, min(remaining, self._settings.request_timeout)),
            )
            last_value = result.get("value")
            if result.get("truthy") is True:
                return {
                    "expression": expression_text,
                    "matched": True,
                    "timed_out": False,
                    "value": last_value,
                    "attempts": attempts,
                    "elapsed_seconds": loop.time() - started,
                }
            remaining = deadline - loop.time()
            if remaining <= 0:
                continue
            await asyncio.sleep(min(wait_interval, remaining))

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
            if item == "game":
                self._bridges.pop(root, None)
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
            failed = returncode != 0 or any(
                marker in stdout or marker in stderr
                for marker in ("SCRIPT ERROR:", "Parse Error", "Failed to load script")
            )
            if failed:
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
        self._bridges.clear()
