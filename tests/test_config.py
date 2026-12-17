from pathlib import Path

import pytest

from gdmcp.config import (
    DEFAULT_KILL_GRACE,
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_MAX_OUTPUT_LINES,
    DEFAULT_REQUEST_TIMEOUT,
    Settings,
)
from gdmcp.errors import ErrorCode, GdmcpError


def test_defaults() -> None:
    settings = Settings.from_env({})
    assert settings.project_path is None
    assert settings.godot_bin is None
    assert settings.request_timeout == DEFAULT_REQUEST_TIMEOUT
    assert settings.kill_grace == DEFAULT_KILL_GRACE
    assert settings.max_output_bytes == DEFAULT_MAX_OUTPUT_BYTES
    assert settings.max_output_lines == DEFAULT_MAX_OUTPUT_LINES
    assert settings.debug is False


def test_env_overrides(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    settings = Settings.from_env(
        {
            "GDMCP_PROJECT": str(project),
            "GODOT_BIN": " godot4 ",
            "GDMCP_REQUEST_TIMEOUT": "12.5",
            "GDMCP_KILL_GRACE": "0",
            "GDMCP_MAX_OUTPUT_BYTES": "1024",
            "GDMCP_MAX_OUTPUT_LINES": "50",
            "GDMCP_DEBUG": "YES",
        }
    )
    assert settings.project_path == project.resolve()
    assert settings.godot_bin == "godot4"
    assert settings.request_timeout == 12.5
    assert settings.kill_grace == 0
    assert settings.max_output_bytes == 1024
    assert settings.max_output_lines == 50
    assert settings.debug is True


def test_relative_project_path_resolves_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(tmp_path)
    settings = Settings.from_env({"GDMCP_PROJECT": "project"})
    assert settings.project_path == project.resolve()


def test_auto_detects_project_root_from_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "game"
    project.mkdir()
    (project / "project.godot").write_text("config_version=5\n")
    nested = project / "scripts"
    nested.mkdir()
    monkeypatch.chdir(nested)
    settings = Settings.from_env({})
    assert settings.project_path == project.resolve()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GDMCP_REQUEST_TIMEOUT", "0"),
        ("GDMCP_REQUEST_TIMEOUT", "-1"),
        ("GDMCP_REQUEST_TIMEOUT", "nan"),
        ("GDMCP_REQUEST_TIMEOUT", "inf"),
        ("GDMCP_REQUEST_TIMEOUT", "abc"),
        ("GDMCP_KILL_GRACE", "-0.1"),
        ("GDMCP_KILL_GRACE", "nan"),
        ("GDMCP_KILL_GRACE", "abc"),
        ("GDMCP_MAX_OUTPUT_BYTES", "3"),
        ("GDMCP_MAX_OUTPUT_BYTES", "0"),
        ("GDMCP_MAX_OUTPUT_BYTES", "abc"),
        ("GDMCP_MAX_OUTPUT_LINES", "0"),
        ("GDMCP_MAX_OUTPUT_LINES", "abc"),
        ("GDMCP_DEBUG", "maybe"),
    ],
)
def test_invalid_env_values(name: str, value: str) -> None:
    with pytest.raises(GdmcpError) as exc:
        Settings.from_env({name: value})
    assert exc.value.code is ErrorCode.INVALID_CONFIG


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("true", True), ("1", True), ("on", True), ("false", False), ("0", False), ("off", False)],
)
def test_boolean_values(raw: str, expected: bool) -> None:
    assert Settings.from_env({"GDMCP_DEBUG": raw}).debug is expected


def test_empty_optional_env_values_are_ignored() -> None:
    settings = Settings.from_env({"GDMCP_PROJECT": "  ", "GODOT_BIN": "  "})
    assert settings.project_path is None
    assert settings.godot_bin is None


def test_missing_project_path(tmp_path: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        Settings.from_env({"GDMCP_PROJECT": str(tmp_path / "missing")})
    assert exc.value.code is ErrorCode.NOT_FOUND


def test_project_path_must_be_directory(tmp_path: Path) -> None:
    file_path = tmp_path / "file.txt"
    file_path.write_text("x")
    with pytest.raises(GdmcpError) as exc:
        Settings.from_env({"GDMCP_PROJECT": str(file_path)})
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_direct_settings_validation() -> None:
    with pytest.raises(GdmcpError) as exc:
        Settings(request_timeout=0)
    assert exc.value.code is ErrorCode.INVALID_CONFIG
    with pytest.raises(GdmcpError) as exc:
        Settings(godot_bin="  ")
    assert exc.value.code is ErrorCode.INVALID_CONFIG
