from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.scaffold import ScaffoldService


async def test_scaffold_project_templates_and_conflicts(tmp_path: Path) -> None:
    service = ScaffoldService(Settings())
    target = tmp_path / "new-game"
    result = await service.scaffold_project(str(target), name="New Game", template="3d")
    assert result["template"] == "3d"
    assert result["main_scene"] == "res://main.tscn"
    assert (target / "project.godot").is_file()
    assert (target / "main.tscn").is_file()
    assert "Node3D" in (target / "main.tscn").read_text()
    assert "Camera3D" in (target / "main.gd").read_text()

    with pytest.raises(GdmcpError) as exc:
        await service.scaffold_project(str(target), template="2d")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    await service.scaffold_project(str(target), template="2d", overwrite=True)
    assert "Node2D" in (target / "main.tscn").read_text()

    for kwargs in (
        {"path": str(tmp_path / "x"), "template": "bad"},
        {"path": str(tmp_path / "x"), "name": ""},
        {"path": ""},
        {"path": str(tmp_path / "x"), "overwrite": "yes"},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.scaffold_project(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    file_target = tmp_path / "file"
    file_target.write_text("x")
    with pytest.raises(GdmcpError) as exc:
        await service.scaffold_project(str(file_target))
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
