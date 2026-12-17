import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from .errors import ErrorCode, GdmcpError
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path

INT64_MIN = -(2**63)
INT64_MAX = 2**63 - 1
MAX_DEPTH = 32

RESOURCE_EXTENSIONS = frozenset(
    {".tres", ".res", ".theme", ".material", ".gdshader", ".shader"}
)
VECTOR_SIZES: dict[str, tuple[int, bool]] = {
    "Vector2": (2, False),
    "Vector2i": (2, True),
    "Vector3": (3, False),
    "Vector3i": (3, True),
    "Vector4": (4, False),
    "Vector4i": (4, True),
}
SUPPORTED_TYPES = frozenset(
    {
        *VECTOR_SIZES,
        "Color",
        "NodePath",
        "StringName",
        "Array",
        "Dictionary",
        "Resource",
    }
)


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _check_int(value: int) -> None:
    if value < INT64_MIN or value > INT64_MAX:
        raise _invalid(
            f"Integer out of 64-bit range: {value}",
            hint="Use a value between -2^63 and 2^63-1.",
        )


def _to_float(value: object, *, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _invalid(f"{context} must be a number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise _invalid(f"{context} is too large to convert to a float") from exc
    if not math.isfinite(number):
        raise _invalid(f"{context} must be finite")
    return number


def _check_keys(mapping: Mapping[object, object], allowed: set[str], type_name: str) -> None:
    extra = [str(key) for key in mapping if key not in allowed]
    if extra:
        names = ", ".join(sorted(extra))
        raise _invalid(
            f"Unexpected key(s) for {type_name}: {names}",
            hint=f"Use only: {', '.join(sorted(allowed))}.",
        )


def _parse_plain_dict(
    mapping: Mapping[object, object],
    *,
    project_root: Path | None,
    depth: int,
) -> JsonObject:
    result: JsonObject = {}
    for key, item in mapping.items():
        if not isinstance(key, str):
            raise _invalid("Dictionary keys must be strings")
        result[key] = _parse_value(item, project_root=project_root, depth=depth + 1)
    return result


def _parse_vector(
    mapping: Mapping[object, object],
    type_name: str,
    size: int,
    integer: bool,
) -> JsonObject:
    _check_keys(mapping, {"type", "value"}, type_name)
    raw = mapping.get("value")
    if not isinstance(raw, (list, tuple)):
        raise _invalid(f"{type_name} value must be a list of {size} numbers")
    items = cast(Sequence[object], raw)
    if len(items) != size:
        raise _invalid(f"{type_name} needs exactly {size} numbers, got {len(items)}")
    values: list[JsonValue] = []
    for index, item in enumerate(items):
        if integer:
            if isinstance(item, bool) or not isinstance(item, int):
                raise _invalid(f"{type_name}[{index}] must be an integer")
            _check_int(item)
            values.append(item)
        else:
            values.append(_to_float(item, context=f"{type_name}[{index}]"))
    return {"type": type_name, "value": values}


def _parse_color(mapping: Mapping[object, object]) -> JsonObject:
    _check_keys(mapping, {"type", "value"}, "Color")
    raw = mapping.get("value")
    if not isinstance(raw, (list, tuple)):
        raise _invalid("Color value must be a list of 3 or 4 numbers")
    items = cast(Sequence[object], raw)
    if len(items) not in (3, 4):
        raise _invalid(f"Color needs 3 or 4 numbers, got {len(items)}")
    values: list[JsonValue] = [
        _to_float(item, context=f"Color[{index}]") for index, item in enumerate(items)
    ]
    if len(values) == 3:
        values.append(1.0)
    return {"type": "Color", "value": values}


def _parse_string_value(
    mapping: Mapping[object, object],
    type_name: str,
) -> JsonObject:
    _check_keys(mapping, {"type", "value"}, type_name)
    raw = mapping.get("value")
    if not isinstance(raw, str):
        raise _invalid(f"{type_name} value must be a string")
    if "\x00" in raw:
        raise _invalid(f"{type_name} value must not contain a NUL character")
    return {"type": type_name, "value": raw}


def _parse_array(
    mapping: Mapping[object, object],
    *,
    project_root: Path | None,
    depth: int,
) -> JsonObject:
    _check_keys(mapping, {"type", "value"}, "Array")
    raw = mapping.get("value")
    if not isinstance(raw, (list, tuple)):
        raise _invalid("Array value must be a list")
    items = cast(Sequence[object], raw)
    return {
        "type": "Array",
        "value": [
            _parse_value(item, project_root=project_root, depth=depth + 1) for item in items
        ],
    }


def _parse_dictionary(
    mapping: Mapping[object, object],
    *,
    project_root: Path | None,
    depth: int,
) -> JsonObject:
    _check_keys(mapping, {"type", "value"}, "Dictionary")
    raw = mapping.get("value")
    if not isinstance(raw, Mapping):
        raise _invalid("Dictionary value must be an object")
    return {
        "type": "Dictionary",
        "value": _parse_plain_dict(
            cast(Mapping[object, object], raw),
            project_root=project_root,
            depth=depth,
        ),
    }


def _parse_resource(
    mapping: Mapping[object, object],
    *,
    project_root: Path | None,
) -> JsonObject:
    _check_keys(mapping, {"type", "path"}, "Resource")
    raw_path = mapping.get("path")
    if not isinstance(raw_path, str):
        raise _invalid("Resource path must be a string")
    if project_root is None:
        raise _invalid(
            "Resource path requires a project root",
            hint="Pass project_root when parsing properties with Resource values.",
        )
    resolved = resolve_project_path(
        project_root,
        raw_path,
        must_exist=True,
        expect="file",
        deny_godot_dir=True,
    )
    if resolved.suffix.lower() not in RESOURCE_EXTENSIONS:
        allowed = ", ".join(sorted(RESOURCE_EXTENSIONS))
        raise _invalid(
            f"Resource extension is not allowed: {resolved.suffix or '<none>'}",
            hint=f"Allowed extensions: {allowed}.",
        )
    return {"type": "Resource", "path": to_res_path(project_root, resolved)}


def _parse_typed(
    mapping: Mapping[object, object],
    *,
    project_root: Path | None,
    depth: int,
) -> JsonValue:
    raw_type = mapping.get("type")
    if not isinstance(raw_type, str) or not raw_type:
        raise _invalid(
            "Typed value needs a non-empty string 'type'",
            hint='Use {"type": "Vector2", "value": [x, y]}.',
        )
    type_name = raw_type
    if type_name in VECTOR_SIZES:
        size, integer = VECTOR_SIZES[type_name]
        return _parse_vector(mapping, type_name, size, integer)
    if type_name == "Color":
        return _parse_color(mapping)
    if type_name in ("NodePath", "StringName"):
        return _parse_string_value(mapping, type_name)
    if type_name == "Array":
        return _parse_array(mapping, project_root=project_root, depth=depth)
    if type_name == "Dictionary":
        return _parse_dictionary(mapping, project_root=project_root, depth=depth)
    if type_name == "Resource":
        return _parse_resource(mapping, project_root=project_root)
    supported = ", ".join(sorted(SUPPORTED_TYPES))
    raise _invalid(f"Unsupported typed value: {type_name}", hint=f"Supported types: {supported}.")


def _parse_value(value: object, *, project_root: Path | None, depth: int) -> JsonValue:
    if depth > MAX_DEPTH:
        raise _invalid(
            f"Property value is nested too deeply (max {MAX_DEPTH})",
            hint="Reduce nesting in the property value.",
        )
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        _check_int(value)
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _invalid("Float property values must be finite")
        return value
    if isinstance(value, (list, tuple)):
        items = cast(Sequence[object], value)
        return [
            _parse_value(item, project_root=project_root, depth=depth + 1) for item in items
        ]
    if isinstance(value, dict):
        mapping = cast(Mapping[object, object], value)
        raw_type = mapping.get("type")
        if isinstance(raw_type, str) and raw_type in SUPPORTED_TYPES:
            return _parse_typed(mapping, project_root=project_root, depth=depth)
        return _parse_plain_dict(mapping, project_root=project_root, depth=depth)
    raise _invalid(f"Unsupported property value type: {type(value).__name__}")


def parse_property_value(value: object, *, project_root: Path | None = None) -> JsonValue:
    return _parse_value(value, project_root=project_root, depth=0)


def parse_properties(
    properties: Mapping[str, object],
    *,
    project_root: Path | None = None,
) -> dict[str, JsonValue]:
    result: dict[str, JsonValue] = {}
    for name, value in properties.items():
        if not isinstance(name, str) or not name or "\x00" in name:
            raise _invalid("Property names must be non-empty strings without NUL characters")
        result[name] = parse_property_value(value, project_root=project_root)
    return result
