import math
from collections.abc import Mapping, Sequence
from pathlib import Path

from .config import Settings
from .daemon import DaemonBackend
from .errors import ErrorCode, GdmcpError
from .files import atomic_write_text
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, resolve_project_root, to_res_path
from .properties import parse_property_value

_MATERIAL_EXTENSIONS = frozenset({".tres", ".res", ".material"})
_SHADER_EXTENSIONS = frozenset({".gdshader", ".shader"})
_THEME_EXTENSIONS = frozenset({".tres", ".res", ".theme"})
_ANIMATION_TRACK_TYPES = frozenset(
    {
        "value",
        "position_3d",
        "rotation_3d",
        "scale_3d",
        "blend_shape",
        "method",
        "bezier",
        "audio",
        "animation",
    }
)
_ANIMATION_LOOP_MODES = frozenset({"none", "linear", "pingpong"})
_THEME_KINDS = frozenset({"color", "font_size", "constant", "default_font_size"})


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _finite(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(f"{label} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise _invalid(f"{label} must be finite")
    return number


def _validate_entry_keys(
    mapping: Mapping[str, object],
    allowed: set[str],
    label: str,
) -> None:
    extra = sorted(set(mapping) - allowed)
    if extra:
        raise _invalid(
            f"Unexpected key(s) in {label}: {', '.join(extra)}",
            hint=f"Use only: {', '.join(sorted(allowed))}.",
        )


class DomainService:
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

    def _resource_path(
        self,
        root: Path,
        path: object,
        extensions: frozenset[str],
        *,
        must_exist: bool,
    ) -> tuple[Path, str]:
        if not isinstance(path, str) or not path:
            raise _invalid("Resource path must be a non-empty string")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=must_exist,
            expect="file",
            deny_godot_dir=True,
        )
        if resolved.suffix.lower() not in extensions:
            allowed = ", ".join(sorted(extensions))
            raise _invalid(
                f"Unsupported resource extension: {resolved.suffix or '<none>'}",
                hint=f"Allowed extensions: {allowed}.",
            )
        return resolved, to_res_path(root, resolved)

    async def create_material(
        self,
        path: str,
        material_type: str = "StandardMaterial3D",
        properties: Mapping[str, object] | None = None,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(material_type, str) or not material_type.strip():
            raise _invalid("material_type must be a non-empty string")
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        if properties is not None and not isinstance(properties, Mapping):
            raise _invalid("properties must be an object")
        _, res_path = self._resource_path(
            root,
            path,
            _MATERIAL_EXTENSIONS,
            must_exist=False,
        )
        params: JsonObject = {
            "path": res_path,
            "resource_type": material_type.strip(),
            "overwrite": overwrite,
        }
        if properties is not None:
            parsed: JsonObject = {}
            for name, value in properties.items():
                if not isinstance(name, str) or not name or "\x00" in name:
                    raise _invalid("Property names must be non-empty strings without NUL characters")
                parsed[name] = parse_property_value(value, project_root=root)
            params["properties"] = parsed
        else:
            params["properties"] = {}
        return await self._manager.request(root, "create_resource", params)

    async def create_shader(
        self,
        path: str,
        code: str,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(code, str) or not code.strip():
            raise _invalid("Shader code must be a non-empty string")
        if "\x00" in code:
            raise _invalid("Shader code must not contain NUL characters")
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        resolved, res_path = self._resource_path(
            root,
            path,
            _SHADER_EXTENSIONS,
            must_exist=False,
        )
        existed = resolved.exists()
        if existed and not overwrite:
            raise _invalid(
                f"Shader already exists: {path}",
                hint="Pass overwrite=true to replace it.",
            )
        written = atomic_write_text(resolved, code)
        return {
            "path": res_path,
            "bytes_written": written,
            "created": not existed,
        }

    async def create_animation(
        self,
        path: str,
        tracks: Sequence[Mapping[str, object]],
        project_path: str | None = None,
        *,
        length: float = 1.0,
        loop_mode: str = "none",
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        length_value = _finite(length, "length")
        if length_value <= 0:
            raise _invalid("length must be greater than 0")
        if not isinstance(loop_mode, str) or loop_mode not in _ANIMATION_LOOP_MODES:
            raise _invalid(
                f"Unsupported loop_mode: {loop_mode!r}",
                hint="Use none, linear, or pingpong.",
            )
        if isinstance(tracks, (str, bytes)) or not isinstance(tracks, Sequence):
            raise _invalid("tracks must be a list")
        parsed_tracks: list[JsonValue] = []
        for index, raw_track in enumerate(tracks):
            if not isinstance(raw_track, Mapping):
                raise _invalid(f"tracks[{index}] must be an object")
            track = raw_track
            _validate_entry_keys(track, {"type", "path", "keys"}, f"tracks[{index}]")
            track_type = track.get("type", "value")
            if not isinstance(track_type, str) or track_type not in _ANIMATION_TRACK_TYPES:
                raise _invalid(
                    f"tracks[{index}].type is not supported: {track_type!r}",
                    hint="Use value, position_3d, rotation_3d, scale_3d, blend_shape, method, bezier, audio, or animation.",
                )
            track_path = track.get("path")
            if not isinstance(track_path, str) or not track_path or "\x00" in track_path:
                raise _invalid(f"tracks[{index}].path must be a non-empty string")
            raw_keys = track.get("keys")
            if isinstance(raw_keys, (str, bytes)) or not isinstance(raw_keys, Sequence):
                raise _invalid(f"tracks[{index}].keys must be a list")
            parsed_keys: list[JsonValue] = []
            for key_index, raw_key in enumerate(raw_keys):
                if not isinstance(raw_key, Mapping):
                    raise _invalid(f"tracks[{index}].keys[{key_index}] must be an object")
                key = raw_key
                _validate_entry_keys(
                    key,
                    {"time", "value", "transition"},
                    f"tracks[{index}].keys[{key_index}]",
                )
                if "value" not in key:
                    raise _invalid(f"tracks[{index}].keys[{key_index}] is missing value")
                time_value = _finite(key.get("time", 0.0), "key time")
                if time_value < 0:
                    raise _invalid("Animation key time must be non-negative")
                transition = _finite(key.get("transition", 1.0), "key transition")
                parsed_key: JsonObject = {
                    "time": time_value,
                    "value": parse_property_value(key["value"], project_root=root),
                    "transition": transition,
                }
                parsed_keys.append(parsed_key)
            parsed_tracks.append(
                {
                    "type": track_type,
                    "path": track_path,
                    "keys": parsed_keys,
                }
            )
        _, res_path = self._resource_path(
            root,
            path,
            _MATERIAL_EXTENSIONS,
            must_exist=False,
        )
        params: JsonObject = {
            "path": res_path,
            "length": length_value,
            "loop_mode": loop_mode,
            "tracks": parsed_tracks,
            "overwrite": overwrite,
        }
        return await self._manager.request(root, "create_animation", params)

    async def list_audio_buses(self, project_path: str | None = None) -> JsonObject:
        root = self._root(project_path)
        return await self._manager.request(root, "list_audio_buses", {})

    async def set_audio_bus(
        self,
        name: str,
        project_path: str | None = None,
        *,
        volume_db: float | None = None,
        mute: bool | None = None,
        solo: bool | None = None,
        send: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(name, str) or not name or "\x00" in name:
            raise _invalid("Audio bus name must be a non-empty string without NUL characters")
        params: JsonObject = {"name": name}
        if volume_db is not None:
            params["volume_db"] = _finite(volume_db, "volume_db")
        for key, value in (("mute", mute), ("solo", solo)):
            if value is not None:
                if not isinstance(value, bool):
                    raise _invalid(f"{key} must be a boolean or null")
                params[key] = value
        if send is not None:
            if not isinstance(send, str) or not send or "\x00" in send:
                raise _invalid("send must be a non-empty bus name or null")
            params["send"] = send
        return await self._manager.request(root, "set_audio_bus", params)

    def _parse_theme_properties(
        self,
        root: Path,
        properties: Sequence[Mapping[str, object]],
    ) -> list[JsonValue]:
        if isinstance(properties, (str, bytes)) or not isinstance(properties, Sequence):
            raise _invalid("properties must be a list")
        parsed: list[JsonValue] = []
        for index, raw_entry in enumerate(properties):
            if not isinstance(raw_entry, Mapping):
                raise _invalid(f"properties[{index}] must be an object")
            entry = raw_entry
            _validate_entry_keys(
                entry,
                {"kind", "theme_type", "name", "value"},
                f"properties[{index}]",
            )
            kind = entry.get("kind", "color")
            if not isinstance(kind, str) or kind not in _THEME_KINDS:
                raise _invalid(
                    f"properties[{index}].kind is not supported: {kind!r}",
                    hint="Use color, font_size, constant, or default_font_size.",
                )
            theme_type = entry.get("theme_type", "")
            name = entry.get("name", "")
            if not isinstance(theme_type, str) or not theme_type or "\x00" in theme_type:
                raise _invalid(f"properties[{index}].theme_type must be a non-empty string")
            if not isinstance(name, str) or not name or "\x00" in name:
                raise _invalid(f"properties[{index}].name must be a non-empty string")
            if "value" not in entry:
                raise _invalid(f"properties[{index}] is missing value")
            parsed.append(
                {
                    "kind": kind,
                    "theme_type": theme_type,
                    "name": name,
                    "value": parse_property_value(entry["value"], project_root=root),
                }
            )
        return parsed

    async def create_theme(
        self,
        path: str,
        properties: Sequence[Mapping[str, object]] | None = None,
        project_path: str | None = None,
        *,
        overwrite: bool = False,
    ) -> JsonObject:
        root = self._root(project_path)
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        _, res_path = self._resource_path(
            root,
            path,
            _THEME_EXTENSIONS,
            must_exist=False,
        )
        parsed = self._parse_theme_properties(root, properties or [])
        params: JsonObject = {
            "path": res_path,
            "properties": parsed,
            "overwrite": overwrite,
        }
        return await self._manager.request(root, "create_theme", params)

    async def edit_theme(
        self,
        path: str,
        properties: Sequence[Mapping[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        _, res_path = self._resource_path(
            root,
            path,
            _THEME_EXTENSIONS,
            must_exist=True,
        )
        parsed = self._parse_theme_properties(root, properties)
        return await self._manager.request(
            root,
            "edit_theme",
            {"path": res_path, "properties": parsed},
        )
