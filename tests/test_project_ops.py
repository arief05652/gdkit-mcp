from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.godot import GodotVersion
from gdmcp.process import CommandResult
from gdmcp.project_ops import ProjectOpsService


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    (root / "export_presets.cfg").write_text(
        '[preset.0]\nname="Linux"\nplatform="Linux"\n\n[preset.1]\nname="Windows Desktop"\n'
    )
    return root.resolve()


@pytest.fixture
def service(project: Path, monkeypatch: pytest.MonkeyPatch) -> ProjectOpsService:
    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.project_ops.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.project_ops.detect_godot_version", detect)
    return ProjectOpsService(Settings(project_path=project))


async def test_import_and_export_project_commands(
    project: Path, service: ProjectOpsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        calls.append(list(args))
        if "--export-release" in args or "--export-debug" in args:
            Path(args[-1]).write_bytes(b"binary")
        return CommandResult(0, "out", "err")

    monkeypatch.setattr("gdmcp.project_ops.run_command", fake_run_command)
    imported = await service.import_project()
    assert imported["ok"] is True
    assert calls[-1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--import",
    ]
    exported = await service.export_project(
        "Linux",
        "build/game.x86_64",
        debug=True,
    )
    assert exported["ok"] is True
    assert exported["bytes"] == 6
    assert exported["output_path"] == "res://build/game.x86_64"
    assert calls[-1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--export-debug",
        "Linux",
        str(project / "build" / "game.x86_64"),
    ]
    with pytest.raises(GdmcpError) as exc:
        await service.export_project("Missing", "build/game.x86_64")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint is not None and "Linux" in exc.value.hint
    for kwargs in (
        {"preset": "", "output_path": "build/game"},
        {"preset": "Linux", "output_path": "../escape"},
        {"preset": "Linux", "output_path": "build/game", "debug": "yes"},
        {"preset": "Linux", "output_path": "build/game", "timeout": 1500},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.export_project(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.OUTSIDE_PROJECT)
    (project / "export_presets.cfg").unlink()
    with pytest.raises(GdmcpError) as exc:
        await service.export_project("Linux", "build/game.x86_64")
    assert exc.value.code is ErrorCode.NOT_FOUND
