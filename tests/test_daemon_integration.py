import asyncio
import json
import os
import shutil
import signal
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from gdmcp.batch import BatchService
from gdmcp.config import Settings
from gdmcp.daemon import DaemonManager
from gdmcp.diagnostics import ScriptDiagnosticsService
from gdmcp.domain import DomainService
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.files import FileService
from gdmcp.project_ops import ProjectOpsService
from gdmcp.project_settings import ProjectSettingsService
from gdmcp.runner import ProcessService
from gdmcp.scaffold import ScaffoldService
from gdmcp.scene import SceneService
from gdmcp.testing import SuiteRunner
from gdmcp.uid import UidService


def _find_godot() -> str | None:
    configured = os.environ.get("GODOT_BIN", "").strip()
    if configured:
        candidate = Path(configured).expanduser()
        if candidate.is_file():
            return str(candidate)
        found = shutil.which(configured)
        if found is not None:
            return found
    for name in ("godot", "godot4"):
        found = shutil.which(name)
        if found is not None:
            return found
    return None


GODOT_BIN = _find_godot()
requires_godot = pytest.mark.skipif(GODOT_BIN is None, reason="Godot binary not available")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="GdmcpTest"\n'
    )
    return root.resolve()


@pytest.fixture
def settings(project: Path) -> Settings:
    return Settings(
        project_path=project,
        godot_bin=GODOT_BIN,
        request_timeout=20.0,
        kill_grace=0.5,
    )


@pytest.fixture
async def manager(settings: Settings) -> AsyncIterator[DaemonManager]:
    instance = DaemonManager(settings)
    try:
        yield instance
    finally:
        await instance.close()


@requires_godot
async def test_scene_workflow(project: Path, settings: Settings, manager: DaemonManager) -> None:
    service = SceneService(settings, manager)
    created = await service.create_scene(
        "scenes/main.tscn",
        root_name="Main",
        root_type="Node2D",
    )
    assert created["scene_path"] == "res://scenes/main.tscn"
    assert created["dirty"] is False
    assert (project / "scenes" / "main.tscn").is_file()

    added = await service.add_node(
        [
            {
                "name": "Player",
                "type": "Node2D",
                "properties": {"position": {"type": "Vector2", "value": [10, 20]}},
            },
            {
                "parent": "Player",
                "name": "Sprite",
                "type": "Sprite2D",
                "properties": {"modulate": {"type": "Color", "value": [1, 0.5, 0.25]}},
            },
        ]
    )
    assert added["nodes"] == ["Player", "Player/Sprite"]

    tree = await service.get_scene_tree()
    root = tree["root"]
    assert isinstance(root, dict)
    assert root["name"] == "Main"
    children = root["children"]
    assert isinstance(children, list)
    player = children[0]
    assert isinstance(player, dict)
    assert player["path"] == "Player"
    player_props = player["properties"]
    assert isinstance(player_props, dict)
    assert player_props["position"] == {"type": "Vector2", "value": [10.0, 20.0]}

    (project / "player.gd").write_text(
        "extends Node2D\n\n@export var speed: float = 300.0\n"
    )
    attached = await service.attach_script("Player", "player.gd")
    assert attached["script_path"] == "res://player.gd"
    assert attached["dirty"] is True

    updated = await service.set_node_property("Player", "speed", 450)
    assert updated["value"] == 450.0
    assert updated["dirty"] is True
    await service.set_node_property("Player", "position", {"type": "Vector2", "value": [5, 6]})
    saved = await service.save_scene()
    assert saved["dirty"] is False

    saved_text = (project / "scenes" / "main.tscn").read_text()
    assert "Player" in saved_text
    assert "res://player.gd" in saved_text

    await service.reload_scene()
    reloaded = await service.get_scene_tree()
    reloaded_root = reloaded["root"]
    assert isinstance(reloaded_root, dict)
    reloaded_player = reloaded_root["children"][0]
    assert isinstance(reloaded_player, dict)
    assert reloaded_player["script"] == "res://player.gd"
    reloaded_props = reloaded_player["properties"]
    assert isinstance(reloaded_props, dict)
    assert reloaded_props["position"] == {"type": "Vector2", "value": [5.0, 6.0]}

    removed = await service.remove_node("Player/Sprite")
    assert removed["removed"] == "Player/Sprite"
    saved_as = await service.save_scene_as("scenes/other.tscn")
    assert saved_as["scene_path"] == "res://scenes/other.tscn"
    assert (project / "scenes" / "other.tscn").is_file()

    with pytest.raises(GdmcpError) as exc:
        await service.set_node_property("Player", "not_a_property", 1)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


@requires_godot
async def test_dirty_scene_guard_typed_dict_and_script_validation(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    added = await service.add_node([{"name": "Player", "type": "Node"}])
    assert added["dirty"] is True
    tree = await service.get_scene_tree()
    assert tree["dirty"] is True

    for call in (
        lambda: service.create_scene("other.tscn"),
        lambda: service.open_scene("main.tscn"),
        lambda: service.reload_scene(),
    ):
        with pytest.raises(GdmcpError) as exc:
            await call()
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
        assert "unsaved changes" in exc.value.message

    opened = await service.open_scene("main.tscn", discard=True)
    assert opened["dirty"] is False
    assert (await service.get_scene_tree())["dirty"] is False

    (project / "data.gd").write_text(
        "extends Node\n\n@export var data: Dictionary = {}\n"
    )
    await service.add_node([{"name": "Data", "type": "Node"}])
    await service.attach_script("Data", "data.gd")
    updated = await service.set_node_property(
        "Data", "data", {"type": "enemy", "hp": 3}
    )
    assert updated["dirty"] is True
    assert updated["value"] == {
        "type": "Dictionary",
        "value": {"type": "enemy", "hp": 3},
    }

    with pytest.raises(GdmcpError) as exc:
        await service.set_node_property("Data", "name", "Renamed")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.set_node_property("Data", "data", "not a dictionary")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    (project / "broken.gd").write_text("extends Node\nfunc broken(:\n")
    with pytest.raises(GdmcpError) as exc:
        await service.attach_script("Data", "broken.gd")
    assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.GODOT_ERROR)

    reloaded = await service.reload_scene(discard=True)
    assert reloaded["dirty"] is False


@requires_godot
async def test_daemon_restarts_after_crash_and_restores_working_copy(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    await service.add_node([{"name": "Unsaved", "type": "Node2D"}])
    daemon = await manager.get(project)
    old_pid = daemon.pid
    assert old_pid is not None
    assert (project / ".godot" / "gdmcp" / "recovery.scn").is_file()
    os.kill(old_pid, getattr(signal, "SIGKILL", signal.SIGTERM))
    await asyncio.sleep(0.2)

    tree = await service.get_scene_tree()
    assert daemon.pid is not None
    assert daemon.pid != old_pid
    assert tree["dirty"] is True
    root = tree["root"]
    assert isinstance(root, dict)
    children = root["children"]
    assert isinstance(children, list)
    unsaved = children[0]
    assert isinstance(unsaved, dict)
    assert unsaved["name"] == "Unsaved"

    await service.save_scene()
    assert "Unsaved" in (project / "main.tscn").read_text()


@requires_godot
async def test_reconnect_and_multiple_connections_keep_working_copy(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    await service.add_node([{"name": "Player", "type": "Node2D"}])
    daemon = await manager.get(project)
    original_pid = daemon.pid
    assert original_pid is not None
    port = daemon._port
    token = daemon._token
    assert port is not None and token is not None

    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        request = {"id": 99, "token": token, "method": "hello", "params": {}}
        writer.write((json.dumps(request) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout=5)
        response = json.loads(line)
        assert response["ok"] is True
        assert response["result"]["pid"] == original_pid
        assert response["result"]["has_scene"] is True
    finally:
        writer.close()
        await writer.wait_closed()

    await daemon._drop_connection()
    tree = await service.get_scene_tree()
    assert daemon.pid == original_pid
    root = tree["root"]
    assert isinstance(root, dict)
    children = root["children"]
    assert isinstance(children, list)
    assert children[0]["name"] == "Player"


@requires_godot
async def test_clean_close_clears_recovery(project: Path, settings: Settings) -> None:
    manager = DaemonManager(settings)
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    await service.add_node([{"name": "Temp", "type": "Node"}])
    recovery = project / ".godot" / "gdmcp" / "recovery.scn"
    assert recovery.is_file()
    await manager.close()
    assert not recovery.exists()

    second = DaemonManager(settings)
    try:
        with pytest.raises(GdmcpError) as exc:
            await SceneService(settings, second).get_scene_tree()
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    finally:
        await second.close()


@requires_godot
async def test_project_lock_blocks_second_daemon(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    second = DaemonManager(settings)
    try:
        with pytest.raises(GdmcpError) as exc:
            await second.request(project, "hello")
        assert exc.value.code is ErrorCode.DAEMON_UNAVAILABLE
    finally:
        await second.close()


@requires_godot
async def test_run_project_output_and_headless_check(
    project: Path, settings: Settings
) -> None:
    (project / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="GdmcpTest"\n'
        'run/main_scene="res://main.tscn"\n'
    )
    (project / "main.gd").write_text(
        "extends Node\n\nfunc _ready() -> void:\n\tprint(\"READY_MARKER\")\n\tget_tree().quit(0)\n"
    )
    (project / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Main" type="Node"]\n'
        'script = ExtResource("1")\n'
    )
    processes = ProcessService(settings)
    try:
        started = await processes.run_project(headless=True)
        assert started["process"] == "game"
        waited = await processes.wait_for_output(pattern="READY_MARKER", timeout=20.0)
        assert waited["matched"] is True
        await processes.stop_project()
        output = await processes.get_debug_output(cursor=0)
        entries = output["entries"]
        assert isinstance(entries, list)
        assert any(
            "READY_MARKER" in entry["text"] for entry in entries if isinstance(entry, dict)
        )

        good = await processes.run_headless_check(script_path="main.gd")
        assert good["ok"] is True
        (project / "bad.gd").write_text("extends Node\nfunc broken(:\n")
        bad = await processes.run_headless_check(script_path="bad.gd")
        assert bad["ok"] is False
        assert bad["failed_script"] == "res://bad.gd"
    finally:
        await processes.close()


@requires_godot
async def test_extended_typed_values_and_typed_array(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    (project / "types.gd").write_text(
        "extends Node\n"
        "\n"
        "@export var rect: Rect2 = Rect2()\n"
        "@export var rect_i: Rect2i = Rect2i()\n"
        "@export var transform: Transform2D = Transform2D()\n"
        "@export var transform3: Transform3D = Transform3D()\n"
        "@export var basis: Basis = Basis()\n"
        "@export var quat: Quaternion = Quaternion()\n"
        "@export var plane: Plane = Plane()\n"
        "@export var box: AABB = AABB()\n"
        "@export var projection: Projection = Projection()\n"
        "@export var bytes: PackedByteArray = PackedByteArray()\n"
        "@export var int32s: PackedInt32Array = PackedInt32Array()\n"
        "@export var int64s: PackedInt64Array = PackedInt64Array()\n"
        "@export var float32s: PackedFloat32Array = PackedFloat32Array()\n"
        "@export var float64s: PackedFloat64Array = PackedFloat64Array()\n"
        "@export var strings: PackedStringArray = PackedStringArray()\n"
        "@export var vec2s: PackedVector2Array = PackedVector2Array()\n"
        "@export var vec3s: PackedVector3Array = PackedVector3Array()\n"
        "@export var vec4s: PackedVector4Array = PackedVector4Array()\n"
        "@export var colors: PackedColorArray = PackedColorArray()\n"
        "@export var typed: Array[Vector2] = []\n"
    )
    await service.add_node([{"name": "Types", "type": "Node"}])
    await service.attach_script("Types", "types.gd")
    values: dict[str, object] = {
        "rect": {"type": "Rect2", "value": [1, 2, 3, 4]},
        "rect_i": {"type": "Rect2i", "value": [1, 2, 3, 4]},
        "transform": {"type": "Transform2D", "value": [1, 0, 0, 1, 2, 3]},
        "transform3": {"type": "Transform3D", "value": [1, 0, 0, 0, 1, 0, 0, 0, 1, 4, 5, 6]},
        "basis": {"type": "Basis", "value": [1, 0, 0, 0, 1, 0, 0, 0, 1]},
        "quat": {"type": "Quaternion", "value": [0, 0, 0, 1]},
        "plane": {"type": "Plane", "value": [0, 1, 0, 2]},
        "box": {"type": "AABB", "value": [1, 2, 3, 4, 5, 6]},
        "projection": {"type": "Projection", "value": [float(v) for v in range(16)]},
        "bytes": {"type": "PackedByteArray", "value": [0, 128, 255]},
        "int32s": {"type": "PackedInt32Array", "value": [-1, 2]},
        "int64s": {"type": "PackedInt64Array", "value": [-3, 4]},
        "float32s": {"type": "PackedFloat32Array", "value": [1.5, 2.5]},
        "float64s": {"type": "PackedFloat64Array", "value": [3.5]},
        "strings": {"type": "PackedStringArray", "value": ["a", "b"]},
        "vec2s": {"type": "PackedVector2Array", "value": [[1, 2], [3, 4]]},
        "vec3s": {"type": "PackedVector3Array", "value": [[1, 2, 3]]},
        "vec4s": {"type": "PackedVector4Array", "value": [[1, 2, 3, 4]]},
        "colors": {"type": "PackedColorArray", "value": [[1, 0.5, 0]]},
        "typed": {
            "type": "Array",
            "element_type": "Vector2",
            "value": [{"type": "Vector2", "value": [5, 6]}],
        },
    }
    for name, value in values.items():
        updated = await service.set_node_property("Types", name, value)
        assert updated["dirty"] is True
    tree = await service.get_scene_tree()
    root = tree["root"]
    assert isinstance(root, dict)
    node = root["children"][0]
    assert isinstance(node, dict)
    props = node["properties"]
    assert isinstance(props, dict)
    assert props["rect"] == {"type": "Rect2", "value": [1.0, 2.0, 3.0, 4.0]}
    assert props["rect_i"] == {"type": "Rect2i", "value": [1, 2, 3, 4]}
    assert props["transform"] == {
        "type": "Transform2D",
        "value": [1.0, 0.0, 0.0, 1.0, 2.0, 3.0],
    }
    assert props["transform3"]["value"][9:] == [4.0, 5.0, 6.0]
    assert props["basis"] == {
        "type": "Basis",
        "value": [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0],
    }
    assert props["quat"] == {"type": "Quaternion", "value": [0.0, 0.0, 0.0, 1.0]}
    assert props["plane"] == {"type": "Plane", "value": [0.0, 1.0, 0.0, 2.0]}
    assert props["box"] == {
        "type": "AABB",
        "value": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0],
    }
    assert props["projection"]["value"] == [float(v) for v in range(16)]
    assert props["bytes"] == {"type": "PackedByteArray", "value": [0, 128, 255]}
    assert props["int32s"] == {"type": "PackedInt32Array", "value": [-1, 2]}
    assert props["int64s"] == {"type": "PackedInt64Array", "value": [-3, 4]}
    assert props["float32s"] == {"type": "PackedFloat32Array", "value": [1.5, 2.5]}
    assert props["float64s"] == {"type": "PackedFloat64Array", "value": [3.5]}
    assert props["strings"] == {"type": "PackedStringArray", "value": ["a", "b"]}
    assert props["vec2s"] == {
        "type": "PackedVector2Array",
        "value": [[1.0, 2.0], [3.0, 4.0]],
    }
    assert props["vec3s"] == {"type": "PackedVector3Array", "value": [[1.0, 2.0, 3.0]]}
    assert props["vec4s"] == {
        "type": "PackedVector4Array",
        "value": [[1.0, 2.0, 3.0, 4.0]],
    }
    assert props["colors"] == {
        "type": "PackedColorArray",
        "value": [[1.0, 0.5, 0.0, 1.0]],
    }
    assert props["typed"] == {
        "type": "Array",
        "element_type": "Vector2",
        "value": [{"type": "Vector2", "value": [5.0, 6.0]}],
    }
    with pytest.raises(GdmcpError) as exc:
        await service.set_node_property(
            "Types",
            "typed",
            {"type": "Array", "element_type": "Vector2", "value": ["bad"]},
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


@requires_godot
async def test_resource_create_edit_inline_and_assign(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    service = SceneService(settings, manager)
    created = await service.create_resource(
        "shapes/box.tres",
        "RectangleShape2D",
        properties={"size": {"type": "Vector2", "value": [4, 6]}},
    )
    assert created["path"] == "res://shapes/box.tres"
    assert created["resource_type"] == "RectangleShape2D"
    assert created["saved"] is True
    assert "RectangleShape2D" in (project / "shapes" / "box.tres").read_text()

    edited = await service.edit_resource(
        "shapes/box.tres",
        {"size": {"type": "Vector2", "value": [8, 10]}},
    )
    assert edited["saved"] is True
    assert "Vector2(8, 10)" in (project / "shapes" / "box.tres").read_text()

    with pytest.raises(GdmcpError) as exc:
        await service.create_resource("shapes/box.tres", "RectangleShape2D")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.create_resource("shapes/box.tres", "RectangleShape2D", overwrite=True)
    with pytest.raises(GdmcpError) as exc:
        await service.create_resource("shapes/bad.tres", "Node")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.edit_resource("shapes/missing.tres", {"resource_name": "X"})
    assert exc.value.code is ErrorCode.NOT_FOUND

    (project / "other.tscn").write_text(
        '[gd_scene format=3]\n[node name="Other" type="Node"]\n'
    )
    (project / "holder.gd").write_text(
        "extends Node\n\n@export var shape: Resource\n@export var packed: PackedScene\n"
    )
    await service.create_scene("main.tscn")
    await service.add_node(
        [
            {"name": "Shape", "type": "CollisionShape2D"},
            {"name": "Holder", "type": "Node"},
        ]
    )
    await service.attach_script("Holder", "holder.gd")
    assigned = await service.set_node_property(
        "Shape",
        "shape",
        {"type": "Resource", "path": "res://shapes/box.tres"},
    )
    assert assigned["value"] == {"type": "Resource", "path": "res://shapes/box.tres"}
    inline = await service.set_node_property(
        "Shape",
        "shape",
        {
            "type": "Resource",
            "resource_type": "RectangleShape2D",
            "properties": {"size": {"type": "Vector2", "value": [2, 3]}},
        },
    )
    assert inline["value"]["resource_type"] == "RectangleShape2D"
    assert inline["value"]["properties"]["size"] == {
        "type": "Vector2",
        "value": [2.0, 3.0],
    }
    packed = await service.set_node_property(
        "Holder",
        "packed",
        {"type": "Resource", "path": "res://other.tscn"},
    )
    assert packed["value"] == {"type": "Resource", "path": "res://other.tscn"}


@requires_godot
async def test_run_scene_and_run_script_integration(project: Path, settings: Settings) -> None:
    (project / "runner_test.gd").write_text(
        "extends SceneTree\n"
        "\n"
        "func _initialize() -> void:\n"
        '\tprint("SCRIPT_ARGS:" + ",".join(OS.get_cmdline_user_args()))\n'
        "\tquit(0)\n"
    )
    (project / "scene_runner.gd").write_text(
        "extends Node\n"
        "\n"
        "func _ready() -> void:\n"
        '\tprint("SCENE_MARKER")\n'
        "\tget_tree().quit(0)\n"
    )
    (project / "scene_runner.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://scene_runner.gd" id="1"]\n'
        '[node name="SceneRunner" type="Node"]\n'
        'script = ExtResource("1")\n'
    )
    processes = ProcessService(settings)
    try:
        script_result = await processes.run_script(
            "runner_test.gd", args=["alpha", "beta"]
        )
        assert script_result["ok"] is True
        assert script_result["script_path"] == "res://runner_test.gd"
        assert "SCRIPT_ARGS:alpha,beta" in script_result["stdout"]

        started = await processes.run_scene(
            "scene_runner.tscn", headless=True, args=["ignored"]
        )
        assert started["process"] == "game"
        waited = await processes.wait_for_output(pattern="SCENE_MARKER", timeout=20.0)
        assert waited["matched"] is True
        await processes.stop_project()
        output = await processes.get_debug_output(cursor=0)
        entries = output["entries"]
        assert isinstance(entries, list)
        assert any(
            "SCENE_MARKER" in entry["text"] for entry in entries if isinstance(entry, dict)
        )
    finally:
        await processes.close()


@requires_godot
async def test_uid_tools_with_godot_44(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    (project / "player.gd").write_text("extends Node\n")
    (project / "scene.tscn").write_text(
        '[gd_scene format=3]\n[node name="Root" type="Node"]\n'
    )
    uid_service = UidService(settings, manager)
    try:
        dry = await uid_service.update_project_uids()
    except GdmcpError as exc:
        if exc.code is ErrorCode.UNSUPPORTED_VERSION:
            pytest.skip("Godot 4.4+ required for UID tools")
        raise
    missing = dry["missing_uids"]
    assert isinstance(missing, list)
    assert "res://player.gd" in missing
    assert "res://scene.tscn" in missing
    applied = await uid_service.update_project_uids(dry_run=False)
    assert applied["ok"] is True
    updated = applied["updated"]
    assert isinstance(updated, list)
    assert "res://player.gd" in updated
    assert "res://scene.tscn" in updated
    assert applied["missing_uids_after"] == []
    result = await uid_service.get_uid("player.gd")
    uid = result["uid"]
    assert isinstance(uid, str)
    assert uid.startswith("uid://")
    scene_result = await uid_service.get_uid("scene.tscn")
    scene_uid = scene_result["uid"]
    assert isinstance(scene_uid, str)
    assert scene_uid.startswith("uid://")
    assert f'uid="{scene_uid}"' in (project / "scene.tscn").read_text()


@requires_godot
async def test_phase3_node_ops_groups_signals_filters_and_delete(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    (project / "receiver.gd").write_text(
        "extends Node\n\nfunc on_ready() -> void:\n\tpass\n"
    )
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn", root_name="Main", root_type="Node2D")
    await service.add_node(
        [
            {
                "name": "Player",
                "type": "Node2D",
                "properties": {"position": {"type": "Vector2", "value": [10, 20]}},
            },
            {"parent": "Player", "name": "Child", "type": "Node"},
            {"name": "Other", "type": "Node"},
        ]
    )
    await service.attach_script("Other", "receiver.gd")

    renamed = await service.rename_node("Player", "Hero")
    assert renamed == {
        "old_path": "Player",
        "node_path": "Hero",
        "name": "Hero",
        "dirty": True,
    }
    duplicated = await service.duplicate_node("Hero", new_name="HeroCopy")
    assert duplicated["source"] == "Hero"
    assert duplicated["node_path"] == "HeroCopy"
    copy_tree = await service.get_scene_tree(node_path="HeroCopy", include_properties=False)
    copy_root = copy_tree["root"]
    assert isinstance(copy_root, dict)
    copy_children = copy_root["children"]
    assert isinstance(copy_children, list)
    assert [child["name"] for child in copy_children if isinstance(child, dict)] == ["Child"]

    reparented = await service.reparent_node("HeroCopy", "Other", new_name="Moved")
    assert reparented == {
        "old_path": "HeroCopy",
        "node_path": "Other/Moved",
        "parent": "Other",
        "dirty": True,
    }
    with pytest.raises(GdmcpError) as exc:
        await service.rename_node("Other", "Hero")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.reparent_node("Hero", "Hero/Child")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    batch = await service.set_node_properties(
        [
            {
                "node_path": "Hero",
                "name": "position",
                "value": {"type": "Vector2", "value": [1, 2]},
            },
            {
                "node_path": "Other/Moved",
                "name": "position",
                "value": {"type": "Vector2", "value": [3, 4]},
            },
        ]
    )
    updates = batch["updates"]
    assert isinstance(updates, list)
    assert [item["value"] for item in updates if isinstance(item, dict)] == [
        {"type": "Vector2", "value": [1.0, 2.0]},
        {"type": "Vector2", "value": [3.0, 4.0]},
    ]
    with pytest.raises(GdmcpError) as exc:
        await service.set_node_properties(
            [
                {
                    "node_path": "Hero",
                    "name": "position",
                    "value": {"type": "Vector2", "value": [9, 9]},
                },
                {"node_path": "Hero", "name": "unknown_property", "value": 1},
            ]
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    filtered = await service.get_scene_tree(node_path="Hero", properties=["position"])
    filtered_root = filtered["root"]
    assert isinstance(filtered_root, dict)
    assert filtered_root["path"] == "Hero"
    assert filtered_root["properties"] == {
        "position": {"type": "Vector2", "value": [1.0, 2.0]}
    }
    no_props = await service.get_scene_tree(include_properties=False)
    no_props_root = no_props["root"]
    assert isinstance(no_props_root, dict)
    assert "properties" not in no_props_root
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree(node_path="Missing")
    assert exc.value.code is ErrorCode.NOT_FOUND

    added_group = await service.add_node_group("Hero", "players")
    assert added_group["groups"] == ["players"]
    await service.save_scene()
    await service.reload_scene()
    reloaded = await service.get_scene_tree(node_path="Hero")
    reloaded_root = reloaded["root"]
    assert isinstance(reloaded_root, dict)
    assert reloaded_root["groups"] == ["players"]
    removed_group = await service.remove_node_group("Hero", "players")
    assert removed_group["removed"] is True
    assert removed_group["groups"] == []

    connected = await service.connect_signal("Hero", "ready", "Other", "on_ready")
    assert connected["connected"] is True
    with pytest.raises(GdmcpError) as exc:
        await service.connect_signal("Hero", "missing_signal", "Other", "on_ready")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.save_scene()
    assert "method=\"on_ready\"" in (project / "main.tscn").read_text()
    await service.reload_scene()
    disconnected = await service.disconnect_signal("Hero", "ready", "Other", "on_ready")
    assert disconnected["disconnected"] is True
    await service.save_scene()

    created = await service.create_scene("temp.tscn")
    assert created["scene_path"] == "res://temp.tscn"
    deleted_current = await service.delete_scene("temp.tscn")
    assert deleted_current == {
        "scene_path": "res://temp.tscn",
        "deleted": True,
        "closed": True,
        "dirty": False,
    }
    with pytest.raises(GdmcpError) as exc:
        await service.get_scene_tree()
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    (project / "extra.tscn").write_text(
        '[gd_scene format=3]\n[node name="Extra" type="Node"]\n'
    )
    await service.open_scene("main.tscn")
    deleted_other = await service.delete_scene("extra.tscn")
    assert deleted_other["closed"] is False
    assert deleted_other["deleted"] is True
    assert not (project / "extra.tscn").exists()


@requires_godot
async def test_plain_json_coercion_scene_filter_and_file_delete(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    scenes = SceneService(settings, manager)
    project_settings = ProjectSettingsService(settings, manager)
    await scenes.create_scene("main.tscn", root_name="Main", root_type="Control")
    await scenes.add_node(
        [
            {
                "name": "Background",
                "type": "ColorRect",
                "properties": {
                    "size": [800, 600],
                    "color": {"r": 0.04, "g": 0.06, "b": 0.12, "a": 1.0},
                },
            }
        ]
    )
    size = await scenes.set_node_property("Background", "size", {"x": 640, "y": 480})
    assert size["value"] == {"type": "Vector2", "value": [640.0, 480.0]}
    color = await scenes.set_node_property("Background", "color", "#ff8800")
    color_value = color["value"]
    assert isinstance(color_value, dict)
    assert color_value["type"] == "Color"
    assert color_value["value"] == pytest.approx([1.0, 0.53333336, 0.0, 1.0])
    tree = await scenes.get_scene_tree(node_path="Background", properties=["size", "color"])
    root = tree["root"]
    assert isinstance(root, dict)
    props = root["properties"]
    assert isinstance(props, dict)
    assert props["size"] == {"type": "Vector2", "value": [640.0, 480.0]}
    color_prop = props["color"]
    assert isinstance(color_prop, dict)
    assert color_prop["type"] == "Color"
    assert color_prop["value"] == pytest.approx([1.0, 0.53333336, 0.0, 1.0])
    with pytest.raises(GdmcpError) as exc:
        await scenes.set_node_property("Background", "size", {"x": "bad", "y": 1})
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert "Vector2" in exc.value.message
    assert exc.value.hint is not None and "Vector2" in exc.value.hint

    clear_color = await project_settings.set_project_setting(
        "rendering/environment/defaults/default_clear_color",
        {"r": 0.04, "g": 0.06, "b": 0.12, "a": 1.0},
    )
    clear_value = clear_color["value"]
    assert isinstance(clear_value, dict)
    assert clear_value["type"] == "Color"
    assert clear_value["value"] == pytest.approx([0.04, 0.06, 0.12, 1.0])
    settings_text = (project / "project.godot").read_text()
    assert "default_clear_color=Color(" in settings_text
    assert "default_clear_color={" not in settings_text
    width = await project_settings.set_project_setting(
        "display/window/size/viewport_width",
        800.0,
    )
    assert width["value"] == 800

    files = FileService(
        settings,
        on_file_deleted=lambda root, res_path: manager.request(
            root, "file_deleted", {"path": res_path}
        ),
    )
    await scenes.save_scene()
    await scenes.create_scene("temp.tscn")
    await files.delete_file("temp.tscn")
    with pytest.raises(GdmcpError) as exc:
        await scenes.get_scene_tree()
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


@requires_godot
async def test_phase3_save_guard_script_cache_and_project_settings(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    (project / "cached.gd").write_text(
        "extends Node\n\n@export var value: int = 1\n"
    )
    service = SceneService(settings, manager)
    await service.create_scene("main.tscn")
    await service.add_node([{"name": "Scripted", "type": "Node"}])
    await service.attach_script("Scripted", "cached.gd")
    await service.set_node_property("Scripted", "value", 2)
    await service.save_scene()

    scene_file = project / "main.tscn"
    scene_file.write_text(scene_file.read_text() + "\n; external change\n")
    await service.set_node_property("Scripted", "value", 3)
    with pytest.raises(GdmcpError) as exc:
        await service.save_scene()
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert "changed on disk" in exc.value.message
    overwritten = await service.save_scene(overwrite=True)
    assert overwritten["saved"] is True
    assert "external change" not in scene_file.read_text()

    invalidated = await manager.request(
        project,
        "invalidate_script",
        {"path": "res://cached.gd"},
    )
    assert invalidated["invalidated"] is True
    files = FileService(settings, on_script_changed=manager.invalidate_script)
    await files.write_file("cached.gd", "extends Node\n\n@export var value: int = 5\n")
    await files.write_file("broken.gd", "extends Node\nfunc broken(:\n")
    broken = await manager.request(
        project,
        "invalidate_script",
        {"path": "res://broken.gd"},
    )
    assert broken["invalidated"] is False

    settings_service = ProjectSettingsService(settings, manager)
    initial = await settings_service.get_project_setting("application/config/name")
    assert initial["exists"] is True
    assert initial["value"] == "GdmcpTest"
    updated = await settings_service.set_project_setting(
        "application/config/name",
        "RenamedProject",
    )
    assert updated == {"key": "application/config/name", "value": "RenamedProject", "saved": True}
    assert 'config/name="RenamedProject"' in (project / "project.godot").read_text()

    action = await settings_service.set_input_action(
        "jump",
        [
            {"type": "key", "key": "Space"},
            {"type": "mouse_button", "button": "left"},
            {"type": "joypad_button", "button": 0},
            {"type": "joypad_motion", "axis": 1, "value": 1},
        ],
        deadzone=0.25,
    )
    assert action == {"action": "jump", "deadzone": 0.25, "events": 4, "saved": True}
    fetched_action = await settings_service.get_input_action("jump")
    assert fetched_action["exists"] is True
    assert fetched_action["deadzone"] == 0.25
    fetched_events = fetched_action["events"]
    assert isinstance(fetched_events, list)
    assert fetched_events[0] == {"type": "key", "key": "Space", "physical": True}
    removed_action = await settings_service.remove_input_action("jump")
    assert removed_action["removed"] is True
    assert (await settings_service.get_input_action("jump"))["exists"] is False

    autoload = await settings_service.set_autoload("Game", "cached.gd")
    assert autoload["enabled"] is True
    assert autoload["path"] == "res://cached.gd"
    assert 'Game="*res://cached.gd"' in (project / "project.godot").read_text()
    listed = await settings_service.list_autoloads()
    assert listed["count"] == 1
    autoloads = listed["autoloads"]
    assert isinstance(autoloads, list)
    assert autoloads[0] == {
        "name": "Game",
        "path": "res://cached.gd",
        "enabled": True,
    }
    disabled = await settings_service.set_autoload("Game", "cached.gd", enabled=False)
    assert disabled["enabled"] is False
    listed_disabled = await settings_service.list_autoloads()
    autoloads_disabled = listed_disabled["autoloads"]
    assert isinstance(autoloads_disabled, list)
    assert autoloads_disabled[0]["enabled"] is False
    removed = await settings_service.remove_autoload("Game")
    assert removed["removed"] is True
    assert (await settings_service.list_autoloads())["count"] == 0


@requires_godot
async def test_p0_class_resource_instancing_and_inheritance(
    project: Path, settings: Settings, manager: DaemonManager
) -> None:
    scenes = SceneService(settings, manager)
    class_info = await scenes.get_class_info("Node2D")
    assert class_info["class_name"] == "Node2D"
    assert class_info["parent"] == "CanvasItem"
    assert class_info["is_node"] is True
    properties = class_info["properties"]
    assert isinstance(properties, list)
    position = next(prop for prop in properties if prop["name"] == "position")
    assert position["type"] == "Vector2"
    assert position["default"] == {"type": "Vector2", "value": [0.0, 0.0]}
    with pytest.raises(GdmcpError) as exc:
        await scenes.get_class_info("NoSuchClass")
    assert exc.value.code is ErrorCode.NOT_FOUND

    await scenes.create_resource(
        "shapes/box.tres",
        "RectangleShape2D",
        properties={"size": [4, 6]},
    )
    resource = await scenes.get_resource("shapes/box.tres", properties=["size"])
    assert resource["resource_type"] == "RectangleShape2D"
    resource_props = resource["properties"]
    assert isinstance(resource_props, dict)
    size = resource_props["size"]
    assert isinstance(size, dict)
    assert size["type"] == "Vector2"
    assert size["value"] == pytest.approx([4.0, 6.0])

    await scenes.create_scene("scenes/child.tscn", root_name="Child", root_type="Node2D")
    await scenes.add_node(
        [{"name": "Inner", "type": "Node2D", "properties": {"position": [3, 4]}}]
    )
    await scenes.save_scene()
    await scenes.create_scene("scenes/parent.tscn", root_name="Parent", root_type="Node2D")
    instance = await scenes.instantiate_scene(
        "scenes/child.tscn",
        parent=".",
        name="ChildInstance",
        properties={"position": [5, 6]},
    )
    assert instance["node_path"] == "ChildInstance"
    await scenes.save_scene()
    parent_text = (project / "scenes" / "parent.tscn").read_text()
    assert "instance=ExtResource(" in parent_text
    assert 'path="res://scenes/child.tscn"' in parent_text

    await scenes.create_inherited_scene(
        "scenes/derived.tscn",
        "scenes/child.tscn",
        root_name="Derived",
    )
    await scenes.set_node_property(".", "position", [10, 20])
    await scenes.set_node_property("Inner", "position", [30, 40])
    await scenes.add_node([{"name": "Extra", "type": "Node2D", "parent": "."}])
    await scenes.save_scene()
    derived_text = (project / "scenes" / "derived.tscn").read_text()
    assert "instance=ExtResource(" in derived_text
    assert 'path="res://scenes/child.tscn"' in derived_text
    assert 'name="Extra"' in derived_text
    await scenes.open_scene("scenes/derived.tscn", discard=True)
    derived_root = await scenes.get_scene_tree(node_path=".")
    root_data = derived_root["root"]
    assert isinstance(root_data, dict)
    root_props = root_data["properties"]
    assert isinstance(root_props, dict)
    root_position = root_props["position"]
    assert isinstance(root_position, dict)
    assert root_position["value"] == pytest.approx([10.0, 20.0])


@requires_godot
async def test_p0_runtime_bridge_and_test_runner(
    project: Path, settings: Settings
) -> None:
    (project / "project.godot").write_text(
        'config_version=5\n\n'
        '[application]\n'
        'config/name="RuntimeTest"\n'
        'run/main_scene="res://main.tscn"\n'
    )
    (project / "main.gd").write_text(
        "extends Control\n\n"
        "var state := 0\n\n"
        "func _ready() -> void:\n"
        '\tprint("READY_MARKER")\n\n'
        "func _process(_delta: float) -> void:\n"
        "\tstate += 1\n"
    )
    (project / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Main" type="Control"]\n'
        'script = ExtResource("1")\n'
        '[node name="Title" type="Label" parent="."]\n'
        'offset_left = 10.0\n'
        'offset_top = 8.0\n'
        'offset_right = 200.0\n'
        'offset_bottom = 30.0\n'
        'text = "HELLO"\n'
    )
    processes = ProcessService(settings)
    try:
        await processes.run_project(headless=True)
        waited = await processes.wait_for_output(pattern="READY_MARKER", timeout=20.0)
        assert waited["matched"] is True
        state = await processes.get_game_state()
        assert state["headless"] is True
        assert state["scene_path"] == "res://main.tscn"
        assert state["paused"] is False
        tree = await processes.get_game_tree(include_properties=False)
        root_data = tree["root"]
        assert isinstance(root_data, dict)
        assert root_data["name"] == "Main"
        info = await processes.get_node_info("Title", properties=["text"])
        assert info["type"] == "Label"
        info_props = info["properties"]
        assert isinstance(info_props, dict)
        assert info_props["text"] == "HELLO"
        ui = await processes.get_ui_elements()
        assert ui["count"] == 2
        elements = ui["elements"]
        assert isinstance(elements, list)
        label = next(element for element in elements if element["name"] == "Title")
        assert label["text"] == "HELLO"
        evaluated = await processes.eval_game("state", node_path=".")
        assert evaluated["truthy"] is True
        condition = await processes.wait_for_condition("state > 2", timeout=5.0)
        assert condition["matched"] is True
        assert condition["timed_out"] is False
        with pytest.raises(GdmcpError) as exc:
            await processes.eval_game("state = 1", node_path=".")
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    finally:
        await processes.close()

    tests_dir = project / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_game.gd").write_text(
        'extends "res://.godot/gdmcp/test_suite.gd"\n\n'
        "var value := 0\n\n"
        "func setup() -> void:\n"
        "\tvalue = 1\n\n"
        "func test_pass() -> void:\n"
        "\tassert_eq(value, 1)\n\n"
        "func test_fail() -> void:\n"
        '\tassert_true(false, "boom")\n'
    )
    tests = SuiteRunner(settings)
    result = await tests.run_tests()
    assert result["ok"] is False
    assert result["total"] == 2
    assert result["passed"] == 1
    assert result["failed"] == 1
    test_rows = result["tests"]
    assert isinstance(test_rows, list)
    failing = next(row for row in test_rows if row["name"] == "test_fail")
    assert failing["status"] == "failed"
    assert "boom" in failing["failures"][0]
    filtered = await tests.run_tests(filter="pass")
    assert filtered["ok"] is True
    assert filtered["total"] == 1
    assert filtered["passed"] == 1
    ops = ProjectOpsService(settings)
    imported = await ops.import_project()
    assert imported["ok"] is True


@requires_godot
async def test_game_bridge_input_and_screenshot(
    project: Path, settings: Settings
) -> None:
    (project / "project.godot").write_text(
        'config_version=5\n\n'
        '[application]\n'
        'config/name="BridgeTest"\n'
        'run/main_scene="res://main.tscn"\n\n'
        '[display]\n'
        'window/size/viewport_width=320\n'
        'window/size/viewport_height=180\n\n'
        '[input]\n'
        'jump={\n'
        '"deadzone": 0.5,\n'
        '"events": [Object(InputEventKey,"resource_local_to_scene":false,'
        '"resource_name":"","device":-1,"window_id":0,"alt_pressed":false,'
        '"shift_pressed":false,"ctrl_pressed":false,"meta_pressed":false,'
        '"pressed":false,"keycode":0,"physical_keycode":32,"key_label":0,'
        '"unicode":32,"location":0,"echo":false,"script":null)\n'
        ']\n'
        '}\n'
    )
    (project / "main.gd").write_text(
        "extends Control\n\n"
        "func _ready() -> void:\n"
        '\tprint("READY_MARKER")\n\n'
        "func _input(event: InputEvent) -> void:\n"
        '\tif event.is_action_pressed("jump"):\n'
        '\t\tprint("JUMP_ACTION")\n'
        "\tif event is InputEventKey and event.pressed and event.keycode == KEY_SPACE:\n"
        '\t\tprint("SPACE_KEY")\n'
        "\tif event is InputEventMouseButton and event.pressed:\n"
        '\t\tprint("MOUSE_BUTTON")\n'
    )
    (project / "main.tscn").write_text(
        '[gd_scene load_steps=2 format=3]\n'
        '[ext_resource type="Script" path="res://main.gd" id="1"]\n'
        '[node name="Main" type="Control"]\n'
        "layout_mode = 3\n"
        "anchors_preset = 15\n"
        "anchor_right = 1.0\n"
        "anchor_bottom = 1.0\n"
        'script = ExtResource("1")\n'
        '[node name="Color" type="ColorRect" parent="."]\n'
        "layout_mode = 1\n"
        "anchors_preset = 15\n"
        "anchor_right = 1.0\n"
        "anchor_bottom = 1.0\n"
        "color = Color(0.2, 0.4, 0.8, 1)\n"
    )
    processes = ProcessService(settings)
    try:
        await processes.run_project(headless=True)
        waited = await processes.wait_for_output(pattern="READY_MARKER", timeout=20.0)
        assert waited["matched"] is True
        sent = await processes.send_input(
            [
                {"type": "action", "action": "jump", "pressed": True},
                {"type": "key", "key": "Space", "pressed": True},
                {"type": "mouse_button", "position": [10, 10], "button": "left"},
            ]
        )
        assert sent == {"sent": 3, "process": "game"}
        matched = await processes.wait_for_output(pattern="MOUSE_BUTTON", timeout=20.0)
        assert matched["matched"] is True
        output = await processes.get_debug_output(cursor=0)
        entries = output["entries"]
        assert isinstance(entries, list)
        texts = [entry["text"] for entry in entries if isinstance(entry, dict)]
        assert any("JUMP_ACTION" in text for text in texts)
        assert any("SPACE_KEY" in text for text in texts)
        assert any("MOUSE_BUTTON" in text for text in texts)
        with pytest.raises(GdmcpError) as exc:
            await processes.take_screenshot()
        assert exc.value.code is ErrorCode.GODOT_ERROR
        await processes.stop_project()

        if os.environ.get("CI"):
            pytest.skip("windowed screenshot test skipped on CI without a display")
        if os.name == "posix" and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            pytest.skip("no display available for windowed screenshot test")
        await processes.run_project()
        windowed = await processes.wait_for_output(pattern="READY_MARKER", timeout=20.0)
        assert windowed["matched"] is True
        shot = await processes.take_screenshot(path="screenshots/game.png")
        assert shot["path"] == "res://screenshots/game.png"
        assert shot["width"] == 320
        assert shot["height"] == 180
        assert shot["bytes"] > 0
        shot_path = Path(shot["absolute_path"])
        assert shot_path.is_file()
        data = shot_path.read_bytes()
        assert data[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(data[16:20], "big") == 320
        assert int.from_bytes(data[20:24], "big") == 180
        default_shot = await processes.take_screenshot()
        assert default_shot["path"].startswith("res://.godot/gdmcp/screenshots/")
        assert Path(default_shot["absolute_path"]).is_file()
        await processes.stop_project()
    finally:
        await processes.close()


@requires_godot
async def test_p1_diagnostics_domain_batch_and_scaffold(
    project: Path, settings: Settings, manager: DaemonManager, tmp_path: Path
) -> None:
    scenes = SceneService(settings, manager)
    await scenes.create_scene("scenes/a.tscn", root_name="A", root_type="Node2D")
    await scenes.create_scene("scenes/b.tscn", root_name="B", root_type="Node2D")

    diagnostics = ScriptDiagnosticsService(settings)
    (project / "good.gd").write_text("extends Node\n\nvar value := 1\n")
    checked = await diagnostics.check_script("good.gd")
    assert checked["ok"] is True
    assert checked["diagnostics"] == []
    (project / "bad.gd").write_text("extends Node\nfunc broken(:\n")
    failed = await diagnostics.check_script("bad.gd")
    assert failed["ok"] is False
    rows = failed["diagnostics"]
    assert isinstance(rows, list)
    assert rows[0]["file"] == "res://bad.gd"
    assert rows[0]["line"] == 2
    assert rows[0]["column"] >= 1
    assert "Parse Error" in rows[0]["message"]

    domain = DomainService(settings, manager)
    animation = await domain.create_animation(
        "animations/walk.tres",
        [
            {
                "type": "position_3d",
                "path": "Player:position",
                "keys": [
                    {"time": 0.0, "value": [0, 0, 0]},
                    {"time": 0.5, "value": [1, 0, 0]},
                ],
            }
        ],
        length=1.0,
        loop_mode="linear",
    )
    assert animation["saved"] is True
    assert (project / "animations" / "walk.tres").is_file()
    bus = await domain.set_audio_bus("SFX", volume_db=-6.0)
    assert bus["saved"] is True
    buses = await domain.list_audio_buses()
    assert any(row["name"] == "SFX" for row in buses["buses"] if isinstance(row, dict))
    theme = await domain.create_theme(
        "ui/theme.tres",
        [
            {
                "kind": "color",
                "theme_type": "Button",
                "name": "font_color",
                "value": "#ff0000",
            },
            {
                "kind": "font_size",
                "theme_type": "Button",
                "name": "font_size",
                "value": 24,
            },
        ],
    )
    assert theme["saved"] is True
    resource = await scenes.get_resource("ui/theme.tres")
    props = resource["properties"]
    assert isinstance(props, dict)
    assert props["Button/font_sizes/font_size"] == 24

    original_a = (project / "scenes" / "a.tscn").read_text()
    original_b = (project / "scenes" / "b.tscn").read_text()
    batch = BatchService(settings, manager)
    result = await batch.batch_edit(
        [
            {
                "path": "scenes/a.tscn",
                "operations": [
                    {
                        "op": "add_node",
                        "nodes": [{"name": "ChildA", "type": "Node2D"}],
                    }
                ],
            },
            {
                "path": "scenes/b.tscn",
                "operations": [
                    {
                        "op": "add_node",
                        "nodes": [{"name": "ChildB", "type": "Node"}],
                    }
                ],
            },
        ]
    )
    assert result["ok"] is True
    assert "ChildA" in (project / "scenes" / "a.tscn").read_text()
    assert "ChildB" in (project / "scenes" / "b.tscn").read_text()
    undone = await batch.undo_last_batch()
    assert undone["undone"] is True
    assert (project / "scenes" / "a.tscn").read_text() == original_a
    assert (project / "scenes" / "b.tscn").read_text() == original_b

    scaffold = ScaffoldService(settings)
    target = tmp_path / "new-game"
    created = await scaffold.scaffold_project(str(target), name="New Game", template="2d")
    assert created["saved"] is True
    assert (target / "project.godot").is_file()
    assert "Node2D" in (target / "main.tscn").read_text()
