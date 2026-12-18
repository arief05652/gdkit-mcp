from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.json_types import JsonObject
from gdmcp.scene import SceneService


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str, JsonObject]] = []
        self.closed = False

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        self.calls.append((project_root, method, params or {}))
        return {"method": method}

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    (root / "scenes").mkdir()
    (root / "player.gd").write_text("extends Node2D\n")
    (root / "bad.cs").write_text("// csharp\n")
    return root.resolve()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def service(project: Path, backend: FakeBackend) -> SceneService:
    return SceneService(Settings(project_path=project), backend)


async def test_create_scene_normalizes_path_and_creates_parent(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    result = await service.create_scene("scenes\\main.tscn", root_name="Main", root_type="Node2D")
    assert result["method"] == "create_scene"
    assert backend.calls[-1][0] == project
    assert backend.calls[-1][1] == "create_scene"
    assert backend.calls[-1][2] == {
        "path": "res://scenes/main.tscn",
        "root_type": "Node2D",
        "overwrite": False,
        "discard": False,
        "root_name": "Main",
    }
    assert (project / "nested" / "other.tscn").parent.exists() is False
    await service.create_scene("nested/other.tscn")
    assert (project / "nested").is_dir()


async def test_create_scene_rejects_existing_without_overwrite(
    project: Path, service: SceneService
) -> None:
    (project / "scenes" / "main.tscn").write_text("existing")
    with pytest.raises(GdmcpError) as exc:
        await service.create_scene("scenes/main.tscn")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.create_scene("scenes/main.tscn", overwrite=True)


async def test_scene_paths_reject_escape_and_bad_extensions(
    project: Path, service: SceneService
) -> None:
    for path in ("/etc/passwd", "../outside.tscn", "res://../outside.tscn", ".godot/x.tscn"):
        with pytest.raises(GdmcpError) as exc:
            await service.open_scene(path)
        assert exc.value.code in (ErrorCode.OUTSIDE_PROJECT, ErrorCode.INVALID_ARGUMENT)
    with pytest.raises(GdmcpError) as exc:
        await service.open_scene("scenes/main.txt")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_open_scene_requires_existing_file(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    with pytest.raises(GdmcpError) as exc:
        await service.open_scene("scenes/missing.tscn")
    assert exc.value.code is ErrorCode.NOT_FOUND
    (project / "scenes" / "main.tscn").write_text("scene")
    result = await service.open_scene("scenes/main.tscn")
    assert result["method"] == "open_scene"
    assert backend.calls[-1][2] == {"path": "res://scenes/main.tscn", "discard": False}


async def test_reload_and_save_use_current_scene(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    await service.reload_scene(discard=True)
    assert backend.calls[-1][1:] == ("reload_scene", {"discard": True})
    await service.save_scene()
    assert backend.calls[-1][1:] == ("save_scene", {"overwrite": False})


async def test_get_scene_tree_passes_flag(project: Path, backend: FakeBackend, service: SceneService) -> None:
    await service.get_scene_tree(include_properties=False)
    assert backend.calls[-1][0] == project
    assert backend.calls[-1][1] == "get_scene_tree"
    assert backend.calls[-1][2] == {"include_properties": False}


async def test_add_node_batch_preserves_property_names_and_types(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    (project / "icon.tres").write_text("[gd_resource]")
    result = await service.add_node(
        [
            {
                "name": "Player",
                "type": "Node2D",
                "properties": {
                    "myCustomProp": 1,
                    "position": {"type": "Vector2", "value": [1, 2]},
                    "texture": {"type": "Resource", "path": "icon.tres"},
                },
            },
            {"parent": "./Player", "name": "Sprite", "type": "Sprite2D"},
        ]
    )
    assert result["method"] == "add_node"
    params = backend.calls[-1][2]
    nodes = params["nodes"]
    assert isinstance(nodes, list)
    first = nodes[0]
    assert isinstance(first, dict)
    assert list(first["properties"]) == ["myCustomProp", "position", "texture"]
    assert first["properties"]["myCustomProp"] == 1
    assert first["properties"]["position"] == {"type": "Vector2", "value": [1.0, 2.0]}
    assert first["properties"]["texture"] == {"type": "Resource", "path": "res://icon.tres"}
    second = nodes[1]
    assert isinstance(second, dict)
    assert second["parent"] == "Player"


async def test_add_node_validation(service: SceneService) -> None:
    with pytest.raises(GdmcpError) as exc:
        await service.add_node([])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.add_node([{"name": "Bad/Name"}])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.add_node([{"name": "Node", "parent": "../escape"}])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.add_node([{"name": "Node", "extra": True}])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.add_node([{"type": "Node"}])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_set_node_property_typed(project: Path, backend: FakeBackend, service: SceneService) -> None:
    await service.set_node_property("./Player", "position", {"type": "Vector2", "value": [3, 4]})
    assert backend.calls[-1][1] == "set_node_property"
    assert backend.calls[-1][2] == {
        "node_path": "Player",
        "name": "position",
        "value": {"type": "Vector2", "value": [3.0, 4.0]},
    }
    with pytest.raises(GdmcpError) as exc:
        await service.set_node_property("Player", "position", {"type": "Vector2", "value": [1]})
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_remove_node(project: Path, backend: FakeBackend, service: SceneService) -> None:
    await service.remove_node("Player/Sprite")
    assert backend.calls[-1][1:] == ("remove_node", {"node_path": "Player/Sprite"})
    with pytest.raises(GdmcpError) as exc:
        await service.remove_node("")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_attach_script_validates_extension_and_path(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    await service.attach_script("Player", "player.gd")
    assert backend.calls[-1][1:] == (
        "attach_script",
        {"node_path": "Player", "script_path": "res://player.gd"},
    )
    with pytest.raises(GdmcpError) as exc:
        await service.attach_script("Player", "bad.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.attach_script("Player", "missing.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.attach_script("Player", "missing.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.attach_script("Player", "../outside.gd")
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT


async def test_save_scene_as_overwrite(project: Path, backend: FakeBackend, service: SceneService) -> None:
    (project / "scenes" / "other.tscn").write_text("existing")
    with pytest.raises(GdmcpError) as exc:
        await service.save_scene_as("scenes/other.tscn")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.save_scene_as("scenes/other.tscn", overwrite=True)
    assert backend.calls[-1][1:] == (
        "save_scene_as",
        {"path": "res://scenes/other.tscn", "overwrite": True},
    )


async def test_requires_project_path(backend: FakeBackend) -> None:
    service = SceneService(Settings(), backend)
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree()
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_create_and_edit_resource(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    created = await service.create_resource(
        "shapes\\box.tres",
        "RectangleShape2D",
        properties={"size": {"type": "Vector2", "value": [4, 6]}},
    )
    assert created["method"] == "create_resource"
    assert (project / "shapes").is_dir()
    assert backend.calls[-1][2] == {
        "path": "res://shapes/box.tres",
        "resource_type": "RectangleShape2D",
        "properties": {"size": {"type": "Vector2", "value": [4.0, 6.0]}},
        "overwrite": False,
    }
    (project / "shapes" / "box.tres").write_text("[gd_resource]")
    edited = await service.edit_resource(
        "shapes/box.tres",
        {"size": {"type": "Vector2", "value": [8, 10]}},
    )
    assert edited["method"] == "edit_resource"
    assert backend.calls[-1][2] == {
        "path": "res://shapes/box.tres",
        "properties": {"size": {"type": "Vector2", "value": [8.0, 10.0]}},
    }

    with pytest.raises(GdmcpError) as exc:
        await service.create_resource("shapes/box.txt", "RectangleShape2D")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.create_resource("shapes/box.tres", " ")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.edit_resource("shapes/missing.tres", {"resource_name": "X"})
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.edit_resource("shapes/box.tres", ["not", "a", "dict"])  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_scene_tree_filters_and_save_overwrite(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    await service.get_scene_tree(node_path="./Player", properties=["position", "visible"])
    assert backend.calls[-1][2] == {
        "include_properties": True,
        "node_path": "Player",
        "properties": ["position", "visible"],
    }
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree(node_path="../escape")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree(properties=[""])
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree(include_properties="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.save_scene(overwrite=True)
    assert backend.calls[-1][1:] == ("save_scene", {"overwrite": True})
    with pytest.raises(GdmcpError) as exc:
        await service.save_scene(overwrite="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_batch_node_properties(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    result = await service.set_node_properties(
        [
            {
                "node_path": "./Player",
                "name": "position",
                "value": {"type": "Vector2", "value": [1, 2]},
            },
            {"node_path": "Enemy", "name": "visible", "value": False},
        ]
    )
    assert result["method"] == "set_node_properties"
    assert backend.calls[-1][2] == {
        "updates": [
            {
                "node_path": "Player",
                "name": "position",
                "value": {"type": "Vector2", "value": [1.0, 2.0]},
            },
            {"node_path": "Enemy", "name": "visible", "value": False},
        ]
    }
    for updates in (
        [],
        "not-a-list",
        [{"node_path": "Player", "name": "x"}],
        [{"node_path": "Player", "name": "", "value": 1}],
        [{"node_path": "Player", "name": "x", "value": 1, "extra": True}],
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.set_node_properties(updates)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_node_rename_duplicate_reparent_groups_and_signals(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    await service.rename_node("./Player", "Hero")
    assert backend.calls[-1][1:] == (
        "rename_node",
        {"node_path": "Player", "new_name": "Hero"},
    )
    await service.duplicate_node("Hero", new_name="Hero2", parent=".")
    assert backend.calls[-1][1:] == (
        "duplicate_node",
        {"node_path": "Hero", "new_name": "Hero2", "parent": "."},
    )
    await service.reparent_node(
        "Hero2",
        "Enemy",
        new_name="Moved",
        keep_global_transform=False,
    )
    assert backend.calls[-1][1:] == (
        "reparent_node",
        {
            "node_path": "Hero2",
            "new_parent": "Enemy",
            "keep_global_transform": False,
            "new_name": "Moved",
        },
    )
    await service.add_node_group("Hero", "players", persistent=True)
    assert backend.calls[-1][1:] == (
        "add_node_group",
        {"node_path": "Hero", "group": "players", "persistent": True},
    )
    await service.remove_node_group("Hero", "players")
    assert backend.calls[-1][1:] == (
        "remove_node_group",
        {"node_path": "Hero", "group": "players"},
    )
    await service.connect_signal(
        "Hero",
        "ready",
        "Enemy",
        "on_ready",
        persistent=True,
        deferred=True,
    )
    assert backend.calls[-1][1:] == (
        "connect_signal",
        {
            "source_path": "Hero",
            "signal_name": "ready",
            "target_path": "Enemy",
            "method_name": "on_ready",
            "persistent": True,
            "deferred": True,
        },
    )
    await service.disconnect_signal("Hero", "ready", "Enemy", "on_ready")
    assert backend.calls[-1][1:] == (
        "disconnect_signal",
        {
            "source_path": "Hero",
            "signal_name": "ready",
            "target_path": "Enemy",
            "method_name": "on_ready",
        },
    )
    for call in (
        lambda: service.rename_node("Hero", "Bad/Name"),
        lambda: service.add_node_group("Hero", ""),
        lambda: service.connect_signal("Hero", "", "Enemy", "on_ready"),
        lambda: service.disconnect_signal("Hero", "ready", "Enemy", ""),
        lambda: service.reparent_node("Hero", ".", keep_global_transform="yes"),
    ):
        with pytest.raises(GdmcpError) as exc:
            await call()
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_delete_scene_service(project: Path, backend: FakeBackend, service: SceneService) -> None:
    (project / "scenes" / "main.tscn").write_text("scene")
    result = await service.delete_scene("scenes\\main.tscn", discard=True)
    assert result["method"] == "delete_scene"
    assert backend.calls[-1][1:] == (
        "delete_scene",
        {"path": "res://scenes/main.tscn", "discard": True},
    )
    with pytest.raises(GdmcpError) as exc:
        await service.delete_scene("scenes/missing.tscn")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.delete_scene("scenes/main.tscn", discard="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_class_resource_instantiate_and_inherited_scene_service(
    project: Path, backend: FakeBackend, service: SceneService
) -> None:
    result = await service.get_class_info("Node2D")
    assert result["method"] == "get_class_info"
    assert backend.calls[-1][1:] == ("get_class_info", {"class_name": "Node2D"})
    for name in ("", "Bad\x00Class"):
        with pytest.raises(GdmcpError) as exc:
            await service.get_class_info(name)
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    (project / "scenes" / "shape.tres").write_text("[gd_resource]")
    result = await service.get_resource("scenes/shape.tres", properties=["size"])
    assert result["method"] == "get_resource"
    assert backend.calls[-1][1:] == (
        "get_resource",
        {"path": "res://scenes/shape.tres", "properties": ["size"]},
    )
    with pytest.raises(GdmcpError) as exc:
        await service.get_resource("scenes/missing.tres")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.get_resource("scenes/shape.tres", properties="size")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    (project / "scenes" / "child.tscn").write_text("[gd_scene format=3]\n")
    result = await service.instantiate_scene(
        "scenes/child.tscn",
        parent=".",
        name="Child",
        properties={"position": [1, 2]},
    )
    assert result["method"] == "instantiate_scene"
    assert backend.calls[-1][1:] == (
        "instantiate_scene",
        {
            "scene_path": "res://scenes/child.tscn",
            "parent": ".",
            "name": "Child",
            "properties": {"position": [1, 2]},
        },
    )
    with pytest.raises(GdmcpError) as exc:
        await service.instantiate_scene("scenes/missing.tscn")
    assert exc.value.code is ErrorCode.NOT_FOUND

    result = await service.create_inherited_scene(
        "scenes/derived.tscn",
        "scenes/child.tscn",
        root_name="Derived",
        discard=True,
    )
    assert result["method"] == "create_inherited_scene"
    assert backend.calls[-1][1:] == (
        "create_inherited_scene",
        {
            "path": "res://scenes/derived.tscn",
            "base_path": "res://scenes/child.tscn",
            "overwrite": False,
            "discard": True,
            "root_name": "Derived",
        },
    )
    with pytest.raises(GdmcpError) as exc:
        await service.create_inherited_scene("scenes/derived.scn", "scenes/child.tscn")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.create_inherited_scene("scenes/other.tscn", "scenes/missing.tscn")
    assert exc.value.code is ErrorCode.NOT_FOUND
