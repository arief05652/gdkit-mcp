from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.diagnostics import ScriptDiagnosticsService, parse_diagnostics
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.godot import GodotVersion
from gdmcp.process import CommandResult


def test_parse_diagnostics_structured_errors() -> None:
    output = (
        "SCRIPT ERROR: Parse Error: Expected expression for variable initial value after \"=\".\n"
        "          at: GDScript::reload (res://scripts/player.gd:3)\n"
        "SCRIPT ERROR: Parse Error: Function \"unknown_call()\" not found in base self.\n"
        "          at: GDScript::reload (res://scripts/player.gd:7:5)\n"
    )
    diagnostics = parse_diagnostics(output, "res://fallback.gd")
    assert diagnostics == [
        {
            "file": "res://scripts/player.gd",
            "line": 3,
            "column": 1,
            "message": "Parse Error: Expected expression for variable initial value after \"=\".", 
            "severity": "error",
        },
        {
            "file": "res://scripts/player.gd",
            "line": 7,
            "column": 5,
            "message": 'Parse Error: Function "unknown_call()" not found in base self.',
            "severity": "error",
        },
    ]
    assert parse_diagnostics("res://scripts/player.gd:4 - Parse Error: bad", "x") == [
        {
            "file": "res://scripts/player.gd",
            "line": 4,
            "column": 1,
            "message": "Parse Error: bad",
            "severity": "error",
        }
    ]
    ansi = (
        "\x1b[31mSCRIPT ERROR:\x1b[0m Parse Error: bad token\n"
        "\x1b[90m  at: GDScript::reload (res://scripts/player.gd:2)\x1b[0m\n"
    )
    assert parse_diagnostics(ansi, "res://fallback.gd")[0]["line"] == 2
    bare = "SCRIPT ERROR: Parse Error: bad\n  at: GDScript::reload res://scripts/player.gd:6\n"
    assert parse_diagnostics(bare, "res://fallback.gd")[0]["line"] == 6


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    (root / "player.gd").write_text("extends Node\n")
    return root.resolve()


@pytest.fixture
def service(project: Path, monkeypatch: pytest.MonkeyPatch) -> ScriptDiagnosticsService:
    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw="4.8.stable", major=4, minor=8, patch=None)

    monkeypatch.setattr("gdmcp.diagnostics.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.diagnostics.detect_godot_version", detect)
    return ScriptDiagnosticsService(Settings(project_path=project))


async def test_check_script_runs_godot_and_parses_output(
    project: Path, service: ScriptDiagnosticsService, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        calls.append(list(args))
        return CommandResult(
            0,
            "",
            "SCRIPT ERROR: Parse Error: bad token\n"
            "          at: GDScript::reload (res://player.gd:2)\n",
        )

    monkeypatch.setattr("gdmcp.diagnostics.run_command", fake_run_command)
    result = await service.check_script("player.gd")
    assert result["ok"] is False
    assert calls[-1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--check-only",
        "--script",
        "res://player.gd",
    ]
    diagnostics = result["diagnostics"]
    assert isinstance(diagnostics, list)
    assert diagnostics[0]["line"] == 2
    assert diagnostics[0]["column"] == 1
    assert "bad token" in diagnostics[0]["message"]

    for path in ("missing.gd", "player.txt", ""):
        with pytest.raises(GdmcpError) as exc:
            await service.check_script(path)
        assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.NOT_FOUND)


async def test_check_script_validation(project: Path, service: ScriptDiagnosticsService) -> None:
    (project / "notes.txt").write_text("x")
    with pytest.raises(GdmcpError) as exc:
        await service.check_script("notes.txt")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.check_script("player.gd", timeout=1500)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
