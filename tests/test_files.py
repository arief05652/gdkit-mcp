import os
import stat
from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.files import FileService


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text("config_version=5\n")
    return root.resolve()


@pytest.fixture
def service(project: Path) -> FileService:
    return FileService(Settings(project_path=project))


async def test_delete_file_notifies_scene_callback(project: Path) -> None:
    deleted: list[tuple[Path, str]] = []

    async def on_deleted(root: Path, res_path: str) -> None:
        deleted.append((root, res_path))

    service = FileService(
        Settings(project_path=project),
        on_file_deleted=on_deleted,
    )
    (project / "scene.tscn").write_text("[gd_scene format=3]\n")
    await service.delete_file("scene.tscn")
    assert deleted == [(project, "res://scene.tscn")]


async def test_read_file_lines_and_bounds(project: Path, service: FileService) -> None:
    (project / "lines.txt").write_bytes(b"one\ntwo\nthree\nfour\n")
    first = await service.read_file("lines.txt", offset=2, limit=2)
    assert first["content"] == "two\nthree\n"
    assert first["start_line"] == 2
    assert first["end_line"] == 3
    assert first["lines"] == 2
    assert first["has_more"] is True
    assert first["truncated"] is False

    last = await service.read_file("lines.txt", offset=4)
    assert last["content"] == "four\n"
    assert last["has_more"] is False

    cut = await service.read_file("lines.txt", max_bytes=4)
    assert cut["content"] == "one\n"
    assert cut["truncated"] is True
    assert cut["has_more"] is True

    beyond = await service.read_file("lines.txt", offset=99)
    assert beyond["content"] == ""
    assert beyond["lines"] == 0
    assert beyond["end_line"] is None


async def test_read_file_rejects_escape_godot_cs_and_binary(
    project: Path, service: FileService
) -> None:
    (project / ".godot").mkdir()
    (project / ".godot" / "x.txt").write_text("secret")
    (project / "bad.cs").write_text("class X {}")
    (project / "binary.bin").write_bytes(b"abc\x00def")
    for path in ("/etc/passwd", "../outside.txt", "res://../outside.txt"):
        with pytest.raises(GdmcpError) as exc:
            await service.read_file(path)
        assert exc.value.code in (ErrorCode.OUTSIDE_PROJECT, ErrorCode.INVALID_ARGUMENT)
    with pytest.raises(GdmcpError) as exc:
        await service.read_file(".godot/x.txt")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.read_file("bad.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.read_file("binary.bin")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_write_file_atomic_create_and_overwrite(
    project: Path, service: FileService
) -> None:
    created = await service.write_file("scripts\\player.gd", "extends Node\n")
    assert created["path"] == "res://scripts/player.gd"
    assert created["created"] is True
    assert created["bytes_written"] == len(b"extends Node\n")
    assert (project / "scripts" / "player.gd").read_text() == "extends Node\n"

    with pytest.raises(GdmcpError) as exc:
        await service.write_file("scripts/player.gd", "x", overwrite=False)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    updated = await service.write_file("scripts/player.gd", "extends Node2D\n")
    assert updated["created"] is False
    assert (project / "scripts" / "player.gd").read_text() == "extends Node2D\n"

    for path in ("../escape.gd", ".godot/x.gd", "/tmp/x.gd"):
        with pytest.raises(GdmcpError):
            await service.write_file(path, "x")
    with pytest.raises(GdmcpError) as exc:
        await service.write_file("bad.cs", "class X {}")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE
    with pytest.raises(GdmcpError) as exc:
        await service.write_file("nul.gd", "a\x00b")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


@pytest.mark.skipif(os.name == "nt", reason="POSIX file mode bits")
async def test_atomic_write_preserves_mode_and_uses_umask_for_new_files(
    project: Path, service: FileService
) -> None:
    existing = project / "main.gd"
    existing.write_text("extends Node\n")
    existing.chmod(0o640)
    await service.write_file("main.gd", "extends Node2D\n")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640

    await service.edit_file("main.gd", "Node2D", "Node")
    assert stat.S_IMODE(existing.stat().st_mode) == 0o640

    old_umask = os.umask(0)
    os.umask(old_umask)
    created = await service.write_file("new.gd", "extends Node\n")
    assert created["created"] is True
    assert stat.S_IMODE((project / "new.gd").stat().st_mode) == 0o666 & ~old_umask


async def test_edit_file_unique_replace_all_and_crlf(
    project: Path, service: FileService
) -> None:
    target = project / "data.txt"
    target.write_bytes(b"a\r\nb\r\nb\r\n")
    with pytest.raises(GdmcpError) as exc:
        await service.edit_file("data.txt", "b", "c")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    replaced = await service.edit_file("data.txt", "b", "c", replace_all=True)
    assert replaced["replacements"] == 2
    assert target.read_bytes() == b"a\r\nc\r\nc\r\n"

    unique = await service.edit_file("data.txt", "a", "z")
    assert unique["replacements"] == 1
    assert target.read_bytes() == b"z\r\nc\r\nc\r\n"

    with pytest.raises(GdmcpError) as exc:
        await service.edit_file("data.txt", "missing", "x")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.edit_file("missing.txt", "a", "b")
    assert exc.value.code is ErrorCode.NOT_FOUND


async def test_search_project_literal_regex_glob_and_bounds(
    project: Path, service: FileService
) -> None:
    (project / "a.gd").write_text("func hello():\n    pass\n")
    (project / "b.tscn").write_text("[node name=\"Hello\"]\n")
    (project / ".godot").mkdir()
    (project / ".godot" / "hidden.gd").write_text("hello\n")
    (project / "binary.bin").write_bytes(b"hello\x00")

    literal = await service.search_project("hello", case_sensitive=False, glob="*.gd")
    matches = literal["matches"]
    assert isinstance(matches, list)
    assert len(matches) == 1
    first = matches[0]
    assert isinstance(first, dict)
    assert first["path"] == "res://a.gd"
    assert first["line"] == 1
    assert first["column"] == 6

    regex = await service.search_project(r"func\s+\w+", use_regex=True)
    assert regex["count"] == 1

    with pytest.raises(GdmcpError) as exc:
        await service.search_project("(", use_regex=True)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    limited = await service.search_project("hello", case_sensitive=False, max_results=1)
    assert limited["count"] == 1
    assert limited["truncated"] is True


async def test_delete_and_move_file(project: Path, service: FileService) -> None:
    await service.write_file("scripts/player.gd", "extends Node\n")
    moved = await service.move_file("scripts/player.gd", "renamed/hero.gd")
    assert moved == {
        "source": "res://scripts/player.gd",
        "destination": "res://renamed/hero.gd",
        "moved": True,
    }
    assert not (project / "scripts" / "player.gd").exists()
    assert (project / "renamed" / "hero.gd").read_text() == "extends Node\n"

    (project / "renamed" / "other.gd").write_text("other")
    with pytest.raises(GdmcpError) as exc:
        await service.move_file("renamed/hero.gd", "renamed/other.gd")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    replaced = await service.move_file(
        "renamed/hero.gd",
        "renamed/other.gd",
        overwrite=True,
    )
    assert replaced["destination"] == "res://renamed/other.gd"
    assert (project / "renamed" / "other.gd").read_text() == "extends Node\n"

    deleted = await service.delete_file("renamed/other.gd")
    assert deleted == {"path": "res://renamed/other.gd", "deleted": True}
    assert not (project / "renamed" / "other.gd").exists()
    with pytest.raises(GdmcpError) as exc:
        await service.delete_file("renamed/other.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.move_file("renamed/other.gd", "x.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.move_file("renamed", "x.gd")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.write_file("x.gd", "extends Node\n")
    (project / "bad.cs").write_text("class X {}")
    for source, destination in (
        ("../escape.gd", "x.gd"),
        (".godot/x.gd", "x.gd"),
        ("x.gd", "../escape.gd"),
        ("x.gd", ".godot/x.gd"),
        ("bad.cs", "x.cs"),
    ):
        with pytest.raises(GdmcpError):
            await service.move_file(source, destination)


async def test_script_changed_callback_invalidates_cache(project: Path) -> None:
    calls: list[tuple[Path, str]] = []

    async def changed(root: Path, res_path: str) -> None:
        calls.append((root, res_path))

    service = FileService(Settings(project_path=project), on_script_changed=changed)
    await service.write_file("scripts/player.gd", "extends Node\n")
    assert calls[-1] == (project, "res://scripts/player.gd")
    await service.edit_file("scripts/player.gd", "Node", "Node2D")
    assert calls[-1] == (project, "res://scripts/player.gd")
    await service.move_file("scripts/player.gd", "scripts/hero.gd")
    assert calls[-2:] == [
        (project, "res://scripts/player.gd"),
        (project, "res://scripts/hero.gd"),
    ]
    await service.delete_file("scripts/hero.gd")
    assert calls[-1] == (project, "res://scripts/hero.gd")
    count = len(calls)
    await service.write_file("notes.txt", "hello")
    assert len(calls) == count


async def test_list_resources(project: Path, service: FileService) -> None:
    (project / "main.tscn").write_text("scene")
    (project / "player.gd").write_text("extends Node")
    (project / "data.tres").write_text("resource")
    (project / "shader.gdshader").write_text("shader_type canvas_item;")
    (project / "icon.png").write_bytes(b"\x89PNG")
    (project / ".godot").mkdir()
    (project / ".godot" / "cache.tscn").write_text("ignored")

    result = await service.list_resources()
    resources = result["resources"]
    assert isinstance(resources, list)
    paths = {item["path"]: item["kind"] for item in resources if isinstance(item, dict)}
    assert paths == {
        "res://data.tres": "resource",
        "res://icon.png": "image",
        "res://main.tscn": "scene",
        "res://player.gd": "script",
        "res://shader.gdshader": "shader",
    }
    assert result["count"] == 5
    assert result["truncated"] is False

    limited = await service.list_resources(max_results=2)
    assert limited["count"] == 2
    assert limited["truncated"] is True
