import math
from pathlib import Path

import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.properties import MAX_DEPTH, parse_properties, parse_property_value


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "assets").mkdir(parents=True)
    (root / "assets" / "icon.tres").write_text("[gd_resource]")
    (root / "assets" / "shader.gdshader").write_text("shader_type canvas_item;")
    (root / "script.gd").write_text("extends Node")
    return root.resolve()


def assert_invalid(value: object, root: Path | None = None) -> GdmcpError:
    with pytest.raises(GdmcpError) as exc:
        parse_property_value(value, project_root=root)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    return exc.value


def test_plain_json_values() -> None:
    value = {
        "none": None,
        "bool": True,
        "int": 42,
        "float": 1.5,
        "str": "hello",
        "list": [1, "two", None],
    }
    assert parse_property_value(value) == value


def test_parse_properties_preserves_names(project: Path) -> None:
    parsed = parse_properties(
        {
            "myCustomProp": 1,
            "position": {"type": "Vector2", "value": [1, 2]},
            "script": {"type": "Resource", "path": "res://assets/icon.tres"},
        },
        project_root=project,
    )
    assert list(parsed) == ["myCustomProp", "position", "script"]
    assert parsed["myCustomProp"] == 1
    assert parsed["position"] == {"type": "Vector2", "value": [1.0, 2.0]}
    assert parsed["script"] == {"type": "Resource", "path": "res://assets/icon.tres"}


def test_invalid_property_names() -> None:
    for name in ("", "bad\x00name"):
        with pytest.raises(GdmcpError) as exc:
            parse_properties({name: 1})
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_vectors() -> None:
    assert parse_property_value({"type": "Vector2", "value": [1, 2]}) == {
        "type": "Vector2",
        "value": [1.0, 2.0],
    }
    assert parse_property_value({"type": "Vector3i", "value": [1, -2, 3]}) == {
        "type": "Vector3i",
        "value": [1, -2, 3],
    }
    assert parse_property_value({"type": "Vector4", "value": [1, 2, 3, 4]}) == {
        "type": "Vector4",
        "value": [1.0, 2.0, 3.0, 4.0],
    }
    assert_invalid({"type": "Vector2", "value": [1]})
    assert_invalid({"type": "Vector2", "value": [1, True]})
    assert_invalid({"type": "Vector2i", "value": [1, 2.0]})
    assert_invalid({"type": "Vector2", "value": [1, 2], "extra": 1})
    assert_invalid({"type": "Vector2", "value": [1, math.inf]})


def test_color() -> None:
    assert parse_property_value({"type": "Color", "value": [1, 0.5, 0]}) == {
        "type": "Color",
        "value": [1.0, 0.5, 0.0, 1.0],
    }
    assert parse_property_value({"type": "Color", "value": [0.1, 0.2, 0.3, 0.4]}) == {
        "type": "Color",
        "value": [0.1, 0.2, 0.3, 0.4],
    }
    assert_invalid({"type": "Color", "value": [1, 1]})
    assert_invalid({"type": "Color", "value": [1, 1, 1, 1, 1]})


def test_node_path_and_string_name() -> None:
    assert parse_property_value({"type": "NodePath", "value": "../Player"}) == {
        "type": "NodePath",
        "value": "../Player",
    }
    assert parse_property_value({"type": "StringName", "value": "idle"}) == {
        "type": "StringName",
        "value": "idle",
    }
    assert_invalid({"type": "NodePath", "value": 1})
    assert_invalid({"type": "StringName", "value": "bad\x00"})


def test_array_and_dictionary() -> None:
    assert parse_property_value(
        {"type": "Array", "value": [1, {"type": "Vector2i", "value": [1, 2]}]}
    ) == {"type": "Array", "value": [1, {"type": "Vector2i", "value": [1, 2]}]}
    assert parse_property_value({"plain": {"a": 1}}) == {"plain": {"a": 1}}
    assert parse_property_value(
        {"type": "Dictionary", "value": {"pos": {"type": "Vector2", "value": [1, 2]}}}
    ) == {
        "type": "Dictionary",
        "value": {"pos": {"type": "Vector2", "value": [1.0, 2.0]}},
    }
    assert_invalid({"type": "Array", "value": "nope"})
    assert_invalid({"type": "Dictionary", "value": []})


def test_resource(project: Path) -> None:
    assert parse_property_value(
        {"type": "Resource", "path": "res://assets/icon.tres"}, project_root=project
    ) == {"type": "Resource", "path": "res://assets/icon.tres"}
    assert parse_property_value(
        {"type": "Resource", "path": "assets/shader.gdshader"}, project_root=project
    ) == {"type": "Resource", "path": "res://assets/shader.gdshader"}
    assert parse_property_value(
        {"type": "Resource", "path": "res://script.gd"}, project_root=project
    ) == {"type": "Resource", "path": "res://script.gd"}
    assert_invalid({"type": "Resource", "path": "res://.godot/x.tres"}, project)
    assert_invalid({"type": "Resource", "path": "res://assets/icon.tres"})
    for path in ("/etc/passwd", "res://../outside.tres"):
        with pytest.raises(GdmcpError) as exc:
            parse_property_value({"type": "Resource", "path": path}, project_root=project)
        assert exc.value.code is ErrorCode.OUTSIDE_PROJECT


def test_resource_missing_file_is_not_found(project: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        parse_property_value(
            {"type": "Resource", "path": "res://assets/missing.tres"},
            project_root=project,
        )
    assert exc.value.code is ErrorCode.NOT_FOUND


def test_plain_res_string_is_not_loaded() -> None:
    assert parse_property_value("res://script.gd") == "res://script.gd"


def test_plain_dict_with_type_key_is_not_typed_wrapper() -> None:
    assert parse_property_value({"type": "enemy", "hp": 3}) == {"type": "enemy", "hp": 3}
    assert parse_property_value({"type": "Node3D", "value": 1}) == {
        "type": "Node3D",
        "value": 1,
    }
    assert parse_property_value({"type": 1, "value": 1}) == {"type": 1, "value": 1}
    assert parse_property_value({"type": "", "value": 1}) == {"type": "", "value": 1}
    assert parse_property_value(
        {"type": "enemy", "position": {"type": "Vector2", "value": [1, 2]}}
    ) == {"type": "enemy", "position": {"type": "Vector2", "value": [1.0, 2.0]}}


def test_integer_and_float_limits() -> None:
    assert parse_property_value(2**63 - 1) == 2**63 - 1
    assert parse_property_value(-(2**63)) == -(2**63)
    assert_invalid(2**63)
    assert_invalid(-(2**63) - 1)
    assert_invalid(math.nan)
    assert_invalid(math.inf)


def test_depth_limit() -> None:
    value: object = 1
    for _ in range(MAX_DEPTH + 1):
        value = [value]
    assert_invalid(value)


def test_extended_geometry_types() -> None:
    assert parse_property_value({"type": "Rect2", "value": [1, 2, 3, 4]}) == {
        "type": "Rect2",
        "value": [1.0, 2.0, 3.0, 4.0],
    }
    assert parse_property_value({"type": "Rect2i", "value": [1, 2, 3, 4]}) == {
        "type": "Rect2i",
        "value": [1, 2, 3, 4],
    }
    assert parse_property_value({"type": "Transform2D", "value": [1, 0, 0, 1, 2, 3]}) == {
        "type": "Transform2D",
        "value": [1.0, 0.0, 0.0, 1.0, 2.0, 3.0],
    }
    assert parse_property_value({"type": "Basis", "value": [1, 0, 0, 0, 1, 0, 0, 0, 1]}) == {
        "type": "Basis",
        "value": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
    }
    assert parse_property_value({"type": "Transform3D", "value": list(range(12))}) == {
        "type": "Transform3D",
        "value": [float(value) for value in range(12)],
    }
    assert parse_property_value({"type": "Quaternion", "value": [0, 0, 0, 1]}) == {
        "type": "Quaternion",
        "value": [0.0, 0.0, 0.0, 1.0],
    }
    assert parse_property_value({"type": "Plane", "value": [0, 1, 0, 2]}) == {
        "type": "Plane",
        "value": [0.0, 1.0, 0.0, 2.0],
    }
    assert parse_property_value({"type": "AABB", "value": [1, 2, 3, 4, 5, 6]}) == {
        "type": "AABB",
        "value": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
    }
    assert parse_property_value({"type": "Projection", "value": list(range(16))}) == {
        "type": "Projection",
        "value": [float(value) for value in range(16)],
    }
    assert_invalid({"type": "Transform2D", "value": [1, 2]})
    assert_invalid({"type": "Rect2i", "value": [1, 2, 3, 4.5]})


def test_packed_arrays() -> None:
    assert parse_property_value({"type": "PackedByteArray", "value": [0, 255]}) == {
        "type": "PackedByteArray",
        "value": [0, 255],
    }
    assert parse_property_value({"type": "PackedInt32Array", "value": [-1, 2]}) == {
        "type": "PackedInt32Array",
        "value": [-1, 2],
    }
    assert parse_property_value({"type": "PackedInt64Array", "value": [2**40]}) == {
        "type": "PackedInt64Array",
        "value": [2**40],
    }
    assert parse_property_value({"type": "PackedFloat32Array", "value": [1, 2.5]}) == {
        "type": "PackedFloat32Array",
        "value": [1.0, 2.5],
    }
    assert parse_property_value({"type": "PackedFloat64Array", "value": [3]}) == {
        "type": "PackedFloat64Array",
        "value": [3.0],
    }
    assert parse_property_value({"type": "PackedStringArray", "value": ["a", "b"]}) == {
        "type": "PackedStringArray",
        "value": ["a", "b"],
    }
    assert parse_property_value(
        {"type": "PackedVector2Array", "value": [[1, 2], [3, 4]]}
    ) == {"type": "PackedVector2Array", "value": [[1.0, 2.0], [3.0, 4.0]]}
    assert parse_property_value(
        {"type": "PackedVector3Array", "value": [[1, 2, 3]]}
    ) == {"type": "PackedVector3Array", "value": [[1.0, 2.0, 3.0]]}
    assert parse_property_value(
        {"type": "PackedVector4Array", "value": [[1, 2, 3, 4]]}
    ) == {"type": "PackedVector4Array", "value": [[1.0, 2.0, 3.0, 4.0]]}
    assert parse_property_value(
        {"type": "PackedColorArray", "value": [[1, 0.5, 0]]}
    ) == {"type": "PackedColorArray", "value": [[1.0, 0.5, 0.0, 1.0]]}
    assert_invalid({"type": "PackedByteArray", "value": [256]})
    assert_invalid({"type": "PackedByteArray", "value": [-1]})
    assert_invalid({"type": "PackedInt32Array", "value": [1.5]})
    assert_invalid({"type": "PackedVector2Array", "value": [[1]]})
    assert_invalid({"type": "PackedStringArray", "value": [1]})


def test_typed_array_and_inline_resource(project: Path) -> None:
    assert parse_property_value(
        {
            "type": "Array",
            "element_type": "Vector2",
            "value": [{"type": "Vector2", "value": [1, 2]}],
        }
    ) == {
        "type": "Array",
        "element_type": "Vector2",
        "value": [{"type": "Vector2", "value": [1.0, 2.0]}],
    }
    assert parse_property_value(
        {
            "type": "Resource",
            "resource_type": "RectangleShape2D",
            "properties": {"size": {"type": "Vector2", "value": [4, 6]}},
        },
        project_root=project,
    ) == {
        "type": "Resource",
        "resource_type": "RectangleShape2D",
        "properties": {"size": {"type": "Vector2", "value": [4.0, 6.0]}},
    }
    assert_invalid({"type": "Array", "element_type": "", "value": []})
    assert_invalid({"type": "Resource", "properties": {}}, project)
    assert_invalid({"type": "Resource", "resource_type": "", "properties": {}}, project)
    assert_invalid(
        {"type": "Resource", "resource_type": "RectangleShape2D", "properties": []},
        project,
    )
