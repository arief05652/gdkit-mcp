from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.project import (
    ProjectService,
    parse_project_metadata,
    walk_project_files,
)


def _write_project(root: Path, name: str = "Test Game") -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "project.godot").write_text(
        "config_version=5\n\n"
        "[application]\n"
        f'config/name="{name}"\n'
        'run/main_scene="res://scenes/main.tscn"\n'
        'config/features=PackedStringArray("4.3", "GL Compatibility")\n'
    )


def test_parse_project_metadata() -> None:
    meta = parse_project_metadata(
        "config_version=5\n"
        "[application]\n"
        'config/name="My \\"Game\\""\n'
        'run/main_scene="res://main.tscn"\n'
        'config/features=PackedStringArray("4.4", "Forward Plus")\n'
    )
    assert meta.config_version == 5
    assert meta.name == 'My "Game"'
    assert meta.main_scene == "res://main.tscn"
    assert meta.godot_version == "4.4"
    assert meta.features == ("4.4", "Forward Plus")


async def test_list_projects_bounded_and_skips_hidden(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    _write_project(root / "alpha", "Alpha")
    _write_project(root / "nested" / "beta", "Beta")
    _write_project(root / ".hidden", "Hidden")
    _write_project(root / "node_modules" / "pkg", "Dependency")
    (root / "plain.txt").write_text("not a project")
    service = ProjectService(Settings())

    result = await service.list_projects(str(root))
    projects = result["projects"]
    assert isinstance(projects, list)
    assert [item["name"] for item in projects if isinstance(item, dict)] == ["Alpha", "Beta"]
    assert result["count"] == 2
    assert result["truncated"] is False

    limited = await service.list_projects(str(root), max_projects=1)
    assert limited["count"] == 1
    assert limited["truncated"] is True

    shallow = await service.list_projects(str(root), max_depth=0)
    assert shallow["count"] == 0
    assert shallow["truncated"] is True


async def test_get_project_info_parses_and_caches(tmp_path: Path) -> None:
    project = tmp_path / "project"
    _write_project(project, "My Game")
    (project / "scenes").mkdir()
    (project / "scenes" / "main.tscn").write_text("[gd_scene format=3]")
    (project / "player.gd").write_text("extends Node2D\n")
    (project / "icon.tres").write_text("[gd_resource type=\"Resource\"]")
    (project / "shader.gdshader").write_text("shader_type canvas_item;\n")
    (project / ".godot").mkdir()
    (project / ".godot" / "cache.tscn").write_text("ignored")
    service = ProjectService(Settings(project_path=project))

    first = await service.get_project_info()
    assert first["name"] == "My Game"
    assert first["main_scene"] == "res://scenes/main.tscn"
    assert first["godot_version"] == "4.3"
    assert first["cached"] is False
    structure = first["structure"]
    assert isinstance(structure, dict)
    assert structure["scene_count"] == 1
    assert structure["script_count"] == 1
    assert structure["resource_count"] == 1
    assert structure["shader_count"] == 1

    second = await service.get_project_info()
    assert second["cached"] is True

    _write_project(project, "Renamed")
    cached = await service.get_project_info()
    assert cached["name"] == "My Game"
    refreshed = await service.get_project_info(refresh=True)
    assert refreshed["name"] == "Renamed"
    assert refreshed["cached"] is False


async def test_get_project_info_requires_project_file(tmp_path: Path) -> None:
    service = ProjectService(Settings(project_path=tmp_path))
    with pytest.raises(GdmcpError) as exc:
        await service.get_project_info()
    assert exc.value.code is ErrorCode.NOT_FOUND


def test_walk_project_files_skips_symlinks_and_hidden(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (project / "a.gd").write_text("extends Node")
    sub = project / "sub"
    sub.mkdir()
    (sub / "b.gd").write_text("extends Node")
    (project / ".godot").mkdir()
    (project / ".godot" / "c.gd").write_text("extends Node")
    (project / ".hidden").mkdir()
    (project / ".hidden" / "d.gd").write_text("extends Node")
    outside = tmp_path / "outside.gd"
    outside.write_text("extends Node")
    link = project / "link.gd"
    try:
        link.symlink_to(outside)
    except OSError:
        link = None  # type: ignore[assignment]
    result = walk_project_files(project, extensions=frozenset({".gd"}))
    names = sorted(path.name for path in result.files)
    assert names == ["a.gd", "b.gd"]
    assert result.truncated is False
    if link is not None:
        assert link.name not in names
