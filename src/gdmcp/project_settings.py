import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path

from .config import Settings
from .daemon import DaemonBackend
from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path
from .project import require_project_root, resolve_root
from .properties import parse_property_value

_AUTOLOAD_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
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
_INPUT_BINDING_TYPES = frozenset(
    {"key", "mouse_button", "joypad_button", "joypad_motion"}
)
def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)
def _validate_key(key: object) -> str:
    if not isinstance(key, str) or not key or "\x00" in key:
        raise _invalid("Setting key must be a non-empty string without NUL characters")
    if key != key.strip():
        raise _invalid("Setting key must not have leading or trailing whitespace")
    if key == "config_version":
        raise _invalid("config_version cannot be changed")
    return key
def _validate_action(action: object) -> str:
    if not isinstance(action, str) or not action or "\x00" in action:
        raise _invalid("Input action must be a non-empty string without NUL characters")
    return action
def _require_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise _invalid(f"{name} must be a boolean")
    return value
def _validate_deadzone(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid("deadzone must be a number")
    deadzone = float(value)
    if not math.isfinite(deadzone) or deadzone < 0.0 or deadzone > 1.0:
        raise _invalid("deadzone must be between 0 and 1")
    return deadzone
def _optional_bool(item: Mapping[str, object], name: str, default: bool) -> bool:
    if name not in item:
        return default
    return _require_bool(name, item[name])
def _validate_binding(raw: object, index: int) -> JsonObject:
    if not isinstance(raw, Mapping):
        raise _invalid(f"events[{index}] must be an object")
    item = raw
    kind = item.get("type")
    if not isinstance(kind, str) or kind not in _INPUT_BINDING_TYPES:
        raise _invalid(
            f"Unsupported input binding type in events[{index}]",
            hint="Use key, mouse_button, joypad_button, or joypad_motion.",
        )
    if kind == "key":
        key = item.get("key")
        if not isinstance(key, str) or not key or "\x00" in key:
            raise _invalid(f"events[{index}].key must be a non-empty string")
        binding: JsonObject = {
            "type": "key",
            "key": key,
            "physical": _optional_bool(item, "physical", True),
        }
        for modifier in ("shift", "ctrl", "alt", "meta"):
            if modifier in item:
                binding[modifier] = _require_bool(modifier, item[modifier])
        return binding
    if kind == "mouse_button":
        button = item.get("button", "left")
        if isinstance(button, bool):
            raise _invalid(f"events[{index}].button must be a positive integer or button name")
        if isinstance(button, (int, float)):
            if not math.isfinite(float(button)) or int(button) <= 0:
                raise _invalid(f"events[{index}].button must be positive")
            button_value: JsonValue = int(button)
        elif isinstance(button, str) and button.lower() in _MOUSE_BUTTONS:
            button_value = button.lower()
        else:
            raise _invalid(
                f"Unknown mouse button in events[{index}]",
                hint="Use left, right, middle, wheel_up, wheel_down, or a positive integer.",
            )
        return {"type": "mouse_button", "button": button_value}
    if kind == "joypad_button":
        button = item.get("button")
        if isinstance(button, bool) or not isinstance(button, int) or button < 0:
            raise _invalid(f"events[{index}].button must be a non-negative integer")
        return {"type": "joypad_button", "button": button}
    axis = item.get("axis")
    if isinstance(axis, bool) or not isinstance(axis, int) or axis < 0:
        raise _invalid(f"events[{index}].axis must be a non-negative integer")
    value = item.get("value", 1.0)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(f"events[{index}].value must be a number")
    numeric_value = float(value)
    if not math.isfinite(numeric_value):
        raise _invalid(f"events[{index}].value must be finite")
    return {
        "type": "joypad_motion",
        "axis": axis,
        "value": max(-1.0, min(1.0, numeric_value)),
    }
def _validate_bindings(events: object) -> list[JsonValue]:
    if isinstance(events, (str, bytes)) or not isinstance(events, Sequence):
        raise _invalid("events must be a list of input bindings")
    result: list[JsonValue] = []
    for index, raw in enumerate(events):
        result.append(_validate_binding(raw, index))
    return result
def _validate_autoload_name(name: object) -> str:
    if not isinstance(name, str) or not _AUTOLOAD_NAME_RE.match(name):
        raise _invalid(
            "Autoload name must start with a letter or underscore and contain only letters, digits, and underscores"
        )
    return name
class ProjectSettingsService:
    def __init__(self, settings: Settings, manager: DaemonBackend) -> None:
        self._settings = settings
        self._manager = manager
    def _root(self, project_path: str | None) -> Path:
        return require_project_root(resolve_root(self._settings, project_path))
    async def get_project_setting(
        self,
        key: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(
            root,
            "get_project_setting",
            {"key": _validate_key(key)},
        )
    async def set_project_setting(
        self,
        key: str,
        value: object,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        params: JsonObject = {
            "key": _validate_key(key),
            "value": parse_property_value(value, project_root=root),
        }
        return await self._manager.request(root, "set_project_setting", params)
    async def set_input_action(
        self,
        action: str,
        events: Sequence[Mapping[str, object]],
        project_path: str | None = None,
        *,
        deadzone: float = 0.5,
    ) -> JsonObject:
        root = self._root(project_path)
        params: JsonObject = {
            "action": _validate_action(action),
            "deadzone": _validate_deadzone(deadzone),
            "events": _validate_bindings(events),
        }
        return await self._manager.request(root, "set_input_action", params)
    async def remove_input_action(
        self,
        action: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(
            root,
            "remove_input_action",
            {"action": _validate_action(action)},
        )
    async def get_input_action(
        self,
        action: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(
            root,
            "get_input_action",
            {"action": _validate_action(action)},
        )
    async def set_autoload(
        self,
        name: str,
        path: str,
        project_path: str | None = None,
        *,
        enabled: bool = True,
    ) -> JsonObject:
        root = self._root(project_path)
        valid_name = _validate_autoload_name(name)
        if not isinstance(path, str) or not path:
            raise _invalid("Autoload path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=True,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() != ".gd":
            raise _invalid(
                f"Unsupported autoload script extension: {resolved.suffix or '<none>'}",
                hint="Only GDScript (.gd) files are supported.",
            )
        params: JsonObject = {
            "name": valid_name,
            "path": to_res_path(root, resolved),
            "enabled": _require_bool("enabled", enabled),
        }
        return await self._manager.request(root, "set_autoload", params)
    async def remove_autoload(
        self,
        name: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(
            root,
            "remove_autoload",
            {"name": _validate_autoload_name(name)},
        )
    async def list_autoloads(self, project_path: str | None = None) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(root, "list_autoloads", {})
