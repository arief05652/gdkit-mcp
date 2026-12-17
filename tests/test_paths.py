from pathlib import Path

import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.paths import resolve_project_path, resolve_project_root, to_res_path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "scenes").mkdir(parents=True)
    (root / "scenes" / "main.tscn").write_text("[gd_scene]")
    (root / "foo..bar.tscn").write_text("[gd_scene]")
    return root.resolve()


def test_resolve_relative_and_res_paths(project: Path) -> None:
    expected = project / "scenes" / "main.tscn"
    assert resolve_project_path(project, "scenes/main.tscn", must_exist=True) == expected
    assert resolve_project_path(project, "res://scenes/main.tscn", must_exist=True) == expected
    assert resolve_project_path(project, "scenes/../scenes/main.tscn") == expected


def test_dotdot_in_filename_is_allowed(project: Path) -> None:
    assert resolve_project_path(project, "foo..bar.tscn") == project / "foo..bar.tscn"


@pytest.mark.parametrize(
    "path",
    [
        "/etc/passwd",
        "../outside.tscn",
        "..\\outside.tscn",
        "res://../outside.tscn",
        "res:///etc/passwd",
        "~/outside.tscn",
        "C:/Windows/win.ini",
        "C:\\Windows\\win.ini",
        "C:relative.tscn",
        "//server/share/file.tscn",
        "\\\\server\\share\\file.tscn",
    ],
)
def test_escape_paths_rejected(project: Path, path: str) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, path)
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT


@pytest.mark.parametrize("path", ["", ".", "./", "res://", "bad\x00name"])
def test_invalid_paths_rejected(project: Path, path: str) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, path)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_windows_separators_are_normalized(project: Path) -> None:
    expected = project / "scenes" / "main.tscn"
    assert resolve_project_path(project, "scenes\\main.tscn") == expected
    assert resolve_project_path(project, "res://scenes\\main.tscn") == expected


def test_root_requires_explicit_permission(project: Path) -> None:
    assert resolve_project_path(project, ".", allow_root=True) == project
    assert resolve_project_path(project, "res://", allow_root=True) == project


def test_unsupported_scheme_rejected(project: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, "user://save.json")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_symlink_escape_rejected(project: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.tscn"
    outside.write_text("secret")
    link = project / "link.tscn"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, "link.tscn", must_exist=True)
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT


def test_symlink_inside_project_allowed(project: Path) -> None:
    link = project / "alias.tscn"
    try:
        link.symlink_to(project / "scenes" / "main.tscn")
    except OSError as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    assert resolve_project_path(project, "alias.tscn", must_exist=True) == (
        project / "scenes" / "main.tscn"
    )


def test_dot_godot_writes_rejected(project: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, ".godot/editor.cfg", deny_godot_dir=True)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_must_exist(project: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, "missing.tscn", must_exist=True)
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert resolve_project_path(project, "missing.tscn") == project / "missing.tscn"


def test_expectation_checks(project: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, "scenes", expect="file", must_exist=True)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        resolve_project_path(project, "scenes/main.tscn", expect="dir", must_exist=True)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_resolve_project_root(project: Path, tmp_path: Path) -> None:
    assert resolve_project_root(project) == project
    with pytest.raises(GdmcpError) as exc:
        resolve_project_root(tmp_path / "missing")
    assert exc.value.code is ErrorCode.NOT_FOUND
    file_path = tmp_path / "file.txt"
    file_path.write_text("x")
    with pytest.raises(GdmcpError) as exc:
        resolve_project_root(file_path)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT


def test_to_res_path(project: Path, tmp_path: Path) -> None:
    assert to_res_path(project, project / "scenes" / "main.tscn") == "res://scenes/main.tscn"
    assert to_res_path(project, project) == "res://"
    with pytest.raises(GdmcpError) as exc:
        to_res_path(project, tmp_path / "outside.tscn")
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT
