from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from .config import Settings
from .daemon import DaemonBackend
from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, resolve_project_root, to_res_path
from .properties import parse_properties, parse_property_value

SCENE_EXTENSIONS = frozenset({".tscn", ".scn"})
EDITABLE_RESOURCE_EXTENSIONS = frozenset({".tres", ".res", ".theme", ".material"})
READABLE_RESOURCE_EXTENSIONS = frozenset(
    {
        ".tres",
        ".res",
        ".theme",
        ".material",
        ".gdshader",
        ".shader",
        ".gdshaderinc",
        ".tscn",
        ".scn",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".svg",
        ".bmp",
        ".tga",
        ".ogg",
        ".wav",
        ".mp3",
        ".ttf",
        ".otf",
        ".gd",
    }
)
_ALLOWED_NODE_SPEC_KEYS = frozenset({"parent", "name", "type", "properties"})
_BAD_NODE_NAME_CHARS = frozenset({"/", "\\", ":", "@", '"', "%", "\n", "\r", "\t"})


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _validate_node_path(path: object) -> str:
    if not isinstance(path, str) or not path:
        raise _invalid("node_path must be a non-empty string")
    if path == ".":
        return path
    if "\x00" in path or path.startswith("/") or "\\" in path:
        raise _invalid(
            f"Node path must be relative to the scene root: {path}",
            hint="Use a path like Player/Sprite2D or . for the root.",
        )
    while path.startswith("./"):
        path = path[2:]
    if path == "":
        return "."
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise _invalid(
            f"Invalid node path: {path}",
            hint="Use a path like Player/Sprite2D without . or .. segments.",
        )
    return path


def _validate_node_name(name: object) -> str:
    if not isinstance(name, str) or not name or name in (".", ".."):
        raise _invalid("Node name must be a non-empty string and not . or ..")
    if any(char in name for char in _BAD_NODE_NAME_CHARS):
        raise _invalid(
            f"Invalid character in node name: {name}",
            hint='Avoid / \\ : @ " % and control characters.',
        )
    return name


def _validate_node_type(node_type: object) -> str:
    if not isinstance(node_type, str) or not node_type.strip():
        raise _invalid("Node type must be a non-empty string")
    return node_type.strip()


class SceneService:
    def __init__(self, settings: Settings, manager: DaemonBackend) -> None:
        self._settings = settings
        self._manager = manager

    def _root(self, project_path: str | None) -> Path:
        if project_path is not None:
            return resolve_project_root(project_path)
        if self._settings.project_path is None:
            raise _invalid(
                "Project path is required",
                hint="Set GDMCP_PROJECT or pass project_path.",
            )
        return self._settings.project_path

    def _scene_path(
        self,
        root: Path,
        path: object,
        *,
        must_exist: bool,
        overwrite: bool,
    ) -> tuple[Path, str]:
        if not isinstance(path, str) or not path:
            raise _invalid("Scene path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=False,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() not in SCENE_EXTENSIONS:
            allowed = ", ".join(sorted(SCENE_EXTENSIONS))
            raise _invalid(
                f"Unsupported scene extension: {resolved.suffix or '<none>'}",
                hint=f"Allowed extensions: {allowed}.",
            )
        if must_exist and not resolved.exists():
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"Path not found: {path}",
                hint="Check the path and try again.",
            )
        if resolved.exists() and not overwrite and not must_exist:
            raise _invalid(
                f"Scene already exists: {path}",
                hint="Use open_scene or pass overwrite=true.",
            )
        return resolved, to_res_path(root, resolved)

    def _resource_path(
        self,
        root: Path,
        path: object,
        *,
        must_exist: bool,
        extensions: frozenset[str] = EDITABLE_RESOURCE_EXTENSIONS,
    ) -> tuple[Path, str]:
        if not isinstance(path, str) or not path:
            raise _invalid("Resource path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=False,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() not in extensions:
            allowed = ", ".join(sorted(extensions))
            raise _invalid(
                f"Unsupported resource extension: {resolved.suffix or '<none>'}",
                hint=f"Allowed extensions: {allowed}.",
            )
        if must_exist and not resolved.exists():
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"Path not found: {path}",
                hint="Check the path and try again.",
            )
        return resolved, to_res_path(root, resolved)

    @staticmethod
    def _ensure_parent(resolved: Path) -> None:
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot create directory for {resolved}: {exc}",
                hint="Check project directory permissions.",
            ) from exc

    async def get_scene_tree(
        self,
        project_path: str | None = None,
        *,
        include_properties: bool = True,
        node_path: str | None = None,
        properties: Sequence[str] | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(include_properties, bool):
            raise _invalid("include_properties must be a boolean")
        params: JsonObject = {"include_properties": include_properties}
        if node_path is not None:
            params["node_path"] = _validate_node_path(node_path)
        if properties is not None:
            if isinstance(properties, (str, bytes)) or not isinstance(properties, Sequence):
                raise _invalid("properties must be a list of property names or null")
            names: list[JsonValue] = []
            for index, item in enumerate(properties):
                if not isinstance(item, str) or not item or "\x00" in item:
                    raise _invalid(
                        f"properties[{index}] must be a non-empty string without NUL characters"
                    )
                names.append(item)
            params["properties"] = names
        return await self._manager.request(root, "get_scene_tree", params)

    async def get_class_info(
        self,
        class_name: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(class_name, str) or not class_name or "\x00" in class_name:
            raise _invalid("class_name must be a non-empty string without NUL characters")
        return await self._manager.request(root, "get_class_info", {"class_name": class_name})

    async def get_resource(
        self,
        path: str,
        project_path: str | None = None,
        *,
        properties: Sequence[str] | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        _, res_path = self._resource_path(
            root,
            path,
            must_exist=True,
            extensions=READABLE_RESOURCE_EXTENSIONS,
        )
        params: JsonObject = {"path": res_path}
        if properties is not None:
            if isinstance(properties, (str, bytes)) or not isinstance(properties, Sequence):
                raise _invalid("properties must be a list of property names or null")
            names: list[JsonValue] = []
            for index, item in enumerate(properties):
                if not isinstance(item, str) or not item or "\x00" in item:
                    raise _invalid(
                        f"properties[{index}] must be a non-empty string without NUL characters"
                    )
                names.append(item)
            params["properties"] = names
        return await self._manager.request(root, "get_resource", params)

    async def create_scene(
        self,
        path: str,
        project_path: str | None = None,
        *,
        root_name: str | None = None,
        root_type: str = "Node",
        overwrite: bool = False,
        discard: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(discard, bool):
            raise _invalid("discard must be a boolean")
        resolved, res_path = self._scene_path(
            root,
            path,
            must_exist=False,
            overwrite=overwrite,
        )
        params: JsonObject = {
            "path": res_path,
            "root_type": _validate_node_type(root_type),
            "overwrite": overwrite,
            "discard": discard,
        }
        if root_name is not None:
            params["root_name"] = _validate_node_name(root_name)
        self._ensure_parent(resolved)
        return await self._manager.request(root, "create_scene", params)

    async def open_scene(
        self,
        path: str,
        project_path: str | None = None,
        *,
        discard: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(discard, bool):
            raise _invalid("discard must be a boolean")
        _, res_path = self._scene_path(root, path, must_exist=True, overwrite=False)
        return await self._manager.request(
            root,
            "open_scene",
            {"path": res_path, "discard": discard},
        )

    async def reload_scene(
        self,
        project_path: str | None = None,
        *,
        discard: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(discard, bool):
            raise _invalid("discard must be a boolean")
        return await self._manager.request(root, "reload_scene", {"discard": discard})

    async def add_node(
        self,
        nodes: Sequence[Mapping[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not nodes:
            raise _invalid("nodes must not be empty")
        specs: list[JsonValue] = []
        for index, raw_spec in enumerate(nodes):
            if not isinstance(raw_spec, Mapping):
                raise _invalid(f"nodes[{index}] must be an object")
            spec: Mapping[str, object] = raw_spec
            extra = sorted(set(spec) - _ALLOWED_NODE_SPEC_KEYS)
            if extra:
                raise _invalid(
                    f"Unexpected key(s) in nodes[{index}]: {', '.join(extra)}",
                    hint="Use parent, name, type, and properties.",
                )
            if "name" not in spec:
                raise _invalid(
                    f"nodes[{index}] is missing name",
                    hint='Each node needs {"name":"NodeName","type":"Node","parent":".","properties":{}}.',
                )
            item: JsonObject = {
                "parent": _validate_node_path(spec.get("parent", ".")),
                "name": _validate_node_name(spec["name"]),
                "type": _validate_node_type(spec.get("type", "Node")),
            }
            raw_properties = spec.get("properties")
            if raw_properties is not None:
                if not isinstance(raw_properties, Mapping):
                    raise _invalid(f"nodes[{index}].properties must be an object")
                properties = cast(Mapping[str, object], raw_properties)
                item["properties"] = parse_properties(properties, project_root=root)
            specs.append(item)
        return await self._manager.request(root, "add_node", {"nodes": specs})

    async def set_node_property(
        self,
        node_path: str,
        name: str,
        value: object,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(name, str) or not name or "\x00" in name:
            raise _invalid("Property name must be a non-empty string without NUL characters")
        parsed = parse_property_value(value, project_root=root)
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "name": name,
            "value": parsed,
        }
        return await self._manager.request(root, "set_node_property", params)

    async def set_node_properties(
        self,
        updates: Sequence[Mapping[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if isinstance(updates, (str, bytes)) or not isinstance(updates, Sequence):
            raise _invalid("updates must be a list of property updates")
        if not updates:
            raise _invalid("updates must not be empty")
        allowed = {"node_path", "name", "value"}
        parsed_updates: list[JsonValue] = []
        for index, raw_update in enumerate(updates):
            if not isinstance(raw_update, Mapping):
                raise _invalid(f"updates[{index}] must be an object")
            update = raw_update
            extra = sorted(set(update) - allowed)
            if extra:
                raise _invalid(
                    f"Unexpected key(s) in updates[{index}]: {', '.join(extra)}",
                    hint="Use node_path, name, and value.",
                )
            if "node_path" not in update or "name" not in update or "value" not in update:
                raise _invalid(f"updates[{index}] needs node_path, name, and value")
            name = update["name"]
            if not isinstance(name, str) or not name or "\x00" in name:
                raise _invalid(f"updates[{index}].name must be a non-empty string")
            parsed_updates.append(
                {
                    "node_path": _validate_node_path(update["node_path"]),
                    "name": name,
                    "value": parse_property_value(update["value"], project_root=root),
                }
            )
        return await self._manager.request(
            root,
            "set_node_properties",
            {"updates": parsed_updates},
        )

    async def rename_node(
        self,
        node_path: str,
        new_name: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "new_name": _validate_node_name(new_name),
        }
        return await self._manager.request(root, "rename_node", params)

    async def duplicate_node(
        self,
        node_path: str,
        project_path: str | None = None,
        *,
        new_name: str | None = None,
        parent: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        params: JsonObject = {"node_path": _validate_node_path(node_path)}
        if new_name is not None:
            params["new_name"] = _validate_node_name(new_name)
        if parent is not None:
            params["parent"] = _validate_node_path(parent)
        return await self._manager.request(root, "duplicate_node", params)

    async def reparent_node(
        self,
        node_path: str,
        new_parent: str,
        project_path: str | None = None,
        *,
        new_name: str | None = None,
        keep_global_transform: bool = True,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(keep_global_transform, bool):
            raise _invalid("keep_global_transform must be a boolean")
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "new_parent": _validate_node_path(new_parent),
            "keep_global_transform": keep_global_transform,
        }
        if new_name is not None:
            params["new_name"] = _validate_node_name(new_name)
        return await self._manager.request(root, "reparent_node", params)

    async def instantiate_scene(
        self,
        scene_path: str,
        project_path: str | None = None,
        *,
        parent: str = ".",
        name: str | None = None,
        properties: Mapping[str, object] | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        _, res_path = self._scene_path(root, scene_path, must_exist=True, overwrite=False)
        if properties is not None and not isinstance(properties, Mapping):
            raise _invalid("properties must be an object")
        params: JsonObject = {
            "scene_path": res_path,
            "parent": _validate_node_path(parent),
        }
        if name is not None:
            params["name"] = _validate_node_name(name)
        if properties is not None:
            params["properties"] = parse_properties(properties, project_root=root)
        return await self._manager.request(root, "instantiate_scene", params)

    async def create_inherited_scene(
        self,
        path: str,
        base_path: str,
        project_path: str | None = None,
        *,
        root_name: str | None = None,
        overwrite: bool = False,
        discard: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(overwrite, bool) or not isinstance(discard, bool):
            raise _invalid("overwrite and discard must be booleans")
        resolved, res_path = self._scene_path(
            root,
            path,
            must_exist=False,
            overwrite=overwrite,
        )
        if resolved.suffix.lower() != ".tscn":
            raise _invalid(
                "Inherited scenes must use the .tscn extension",
                hint="Pass a path like scenes/locked_door.tscn.",
            )
        _, base_res_path = self._scene_path(root, base_path, must_exist=True, overwrite=False)
        params: JsonObject = {
            "path": res_path,
            "base_path": base_res_path,
            "overwrite": overwrite,
            "discard": discard,
        }
        if root_name is not None:
            params["root_name"] = _validate_node_name(root_name)
        self._ensure_parent(resolved)
        return await self._manager.request(root, "create_inherited_scene", params)

    async def add_node_group(
        self,
        node_path: str,
        group: str,
        project_path: str | None = None,
        *,
        persistent: bool = True,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(group, str) or not group or "\x00" in group:
            raise _invalid("group must be a non-empty string without NUL characters")
        if not isinstance(persistent, bool):
            raise _invalid("persistent must be a boolean")
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "group": group,
            "persistent": persistent,
        }
        return await self._manager.request(root, "add_node_group", params)

    async def remove_node_group(
        self,
        node_path: str,
        group: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(group, str) or not group or "\x00" in group:
            raise _invalid("group must be a non-empty string without NUL characters")
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "group": group,
        }
        return await self._manager.request(root, "remove_node_group", params)

    async def connect_signal(
        self,
        source_path: str,
        signal_name: str,
        target_path: str,
        method_name: str,
        project_path: str | None = None,
        *,
        persistent: bool = True,
        deferred: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(signal_name, str) or not signal_name or "\x00" in signal_name:
            raise _invalid("signal_name must be a non-empty string without NUL characters")
        if not isinstance(method_name, str) or not method_name or "\x00" in method_name:
            raise _invalid("method_name must be a non-empty string without NUL characters")
        if not isinstance(persistent, bool) or not isinstance(deferred, bool):
            raise _invalid("persistent and deferred must be booleans")
        params: JsonObject = {
            "source_path": _validate_node_path(source_path),
            "signal_name": signal_name,
            "target_path": _validate_node_path(target_path),
            "method_name": method_name,
            "persistent": persistent,
            "deferred": deferred,
        }
        return await self._manager.request(root, "connect_signal", params)

    async def disconnect_signal(
        self,
        source_path: str,
        signal_name: str,
        target_path: str,
        method_name: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(signal_name, str) or not signal_name or "\x00" in signal_name:
            raise _invalid("signal_name must be a non-empty string without NUL characters")
        if not isinstance(method_name, str) or not method_name or "\x00" in method_name:
            raise _invalid("method_name must be a non-empty string without NUL characters")
        params: JsonObject = {
            "source_path": _validate_node_path(source_path),
            "signal_name": signal_name,
            "target_path": _validate_node_path(target_path),
            "method_name": method_name,
        }
        return await self._manager.request(root, "disconnect_signal", params)

    async def delete_scene(
        self,
        path: str,
        project_path: str | None = None,
        *,
        discard: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(discard, bool):
            raise _invalid("discard must be a boolean")
        _, res_path = self._scene_path(root, path, must_exist=True, overwrite=False)
        return await self._manager.request(
            root,
            "delete_scene",
            {"path": res_path, "discard": discard},
        )

    async def remove_node(
        self,
        node_path: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        params: JsonObject = {"node_path": _validate_node_path(node_path)}
        return await self._manager.request(root, "remove_node", params)

    async def attach_script(
        self,
        node_path: str,
        script_path: str,
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(script_path, str) or not script_path:
            raise _invalid("Script path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            script_path,
            must_exist=False,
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
        if not resolved.exists():
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"Path not found: {script_path}",
                hint="Check the script path and try again.",
            )
        if not resolved.is_file():
            raise _invalid(f"Script path is not a file: {script_path}")
        params: JsonObject = {
            "node_path": _validate_node_path(node_path),
            "script_path": to_res_path(root, resolved),
        }
        return await self._manager.request(root, "attach_script", params)

    async def save_scene(
        self,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        return await self._manager.request(root, "save_scene", {"overwrite": overwrite})

    async def save_scene_as(
        self,
        path: str,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        resolved, res_path = self._scene_path(
            root,
            path,
            must_exist=False,
            overwrite=overwrite,
        )
        self._ensure_parent(resolved)
        params: JsonObject = {"path": res_path, "overwrite": overwrite}
        return await self._manager.request(root, "save_scene_as", params)

    async def create_resource(
        self,
        path: str,
        resource_type: str,
        project_path: str | None = None,
        *,
        properties: Mapping[str, object] | None = None,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(resource_type, str) or not resource_type.strip():
            raise _invalid("resource_type must be a non-empty string")
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        if properties is not None and not isinstance(properties, Mapping):
            raise _invalid("properties must be an object")
        resolved, res_path = self._resource_path(root, path, must_exist=False)
        parsed = (
            parse_properties(properties, project_root=root)
            if properties is not None
            else {}
        )
        self._ensure_parent(resolved)
        params: JsonObject = {
            "path": res_path,
            "resource_type": resource_type.strip(),
            "properties": parsed,
            "overwrite": overwrite,
        }
        return await self._manager.request(root, "create_resource", params)

    async def edit_resource(
        self,
        path: str,
        properties: Mapping[str, object],
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(properties, Mapping):
            raise _invalid("properties must be an object")
        _, res_path = self._resource_path(root, path, must_exist=True)
        parsed = parse_properties(properties, project_root=root)
        params: JsonObject = {"path": res_path, "properties": parsed}
        return await self._manager.request(root, "edit_resource", params)
