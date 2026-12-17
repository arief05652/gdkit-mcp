import asyncio
import json
import os
import shutil
import signal
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.daemon import DaemonManager
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.runner import ProcessService
from gdmcp.scene import SceneService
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
