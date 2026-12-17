from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Literal

from .errors import ErrorCode, GdmcpError

PathExpectation = Literal["file", "dir", "any"]


def resolve_project_root(project_path: str | Path) -> Path:
    raw = str(project_path)
    if not raw.strip():
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Project path is empty",
            hint="Pass the path to the Godot project directory.",
        )
    try:
        resolved = Path(project_path).expanduser().resolve(strict=True)
    except FileNotFoundError as exc:
        raise GdmcpError(
            ErrorCode.NOT_FOUND,
            f"Project path not found: {raw}",
            hint="Check the path and try again.",
        ) from exc
    except (OSError, RuntimeError, ValueError) as exc:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            f"Cannot resolve project path: {raw}",
            hint=str(exc),
        ) from exc
    if not resolved.is_dir():
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            f"Project path is not a directory: {resolved}",
            hint="Pass the Godot project directory, not a file.",
        )
    return resolved


def _is_absolute_like(raw: str) -> bool:
    windows = PureWindowsPath(raw)
    return (
        PurePosixPath(raw).is_absolute()
        or windows.is_absolute()
        or bool(windows.drive)
    )


def resolve_project_path(
    root: Path,
    user_path: str,
    *,
    must_exist: bool = False,
    expect: PathExpectation = "any",
    allow_root: bool = False,
    deny_godot_dir: bool = False,
) -> Path:
    root_resolved = resolve_project_root(root)
    if not isinstance(user_path, str):
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Path must be a string",
            hint="Use a path relative to the project root.",
        )
    if not user_path:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Path is empty",
            hint="Use a path relative to the project root.",
        )
    if "\x00" in user_path:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Path contains a NUL character",
            hint="Remove the NUL character from the path.",
        )
    raw = user_path.replace("\\", "/")
    if raw.startswith("res://"):
        raw = raw[len("res://") :]
        if not raw:
            if allow_root:
                return root_resolved
            raise GdmcpError(
                ErrorCode.INVALID_ARGUMENT,
                "Path must point to a file or directory inside the project",
                hint="Add a relative path after res://.",
            )
        if raw.startswith("/"):
            raise GdmcpError(
                ErrorCode.OUTSIDE_PROJECT,
                f"Path escapes project root: {user_path}",
                hint="Use a path inside res:// without a leading slash.",
            )
    elif "://" in raw:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            f"Unsupported path scheme: {user_path}",
            hint="Only relative paths and res:// paths are supported.",
        )

    if raw.startswith("~"):
        raise GdmcpError(
            ErrorCode.OUTSIDE_PROJECT,
            f"Path escapes project root: {user_path}",
            hint="Use a path relative to the project root.",
        )
    if _is_absolute_like(raw):
        raise GdmcpError(
            ErrorCode.OUTSIDE_PROJECT,
            f"Path must be relative to the project root: {user_path}",
            hint="Use a path like scenes/main.tscn or res://scenes/main.tscn.",
        )

    candidate = root_resolved / raw
    try:
        resolved = candidate.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            f"Cannot resolve path: {user_path}",
            hint=str(exc),
        ) from exc

    if not resolved.is_relative_to(root_resolved):
        raise GdmcpError(
            ErrorCode.OUTSIDE_PROJECT,
            f"Path escapes project root: {user_path}",
            hint="Use a path inside the project directory.",
        )
    if not allow_root and resolved == root_resolved:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Path must point inside the project, not to the project root",
            hint="Add a file or directory name.",
        )

    relative = resolved.relative_to(root_resolved)
    if deny_godot_dir and relative.parts and relative.parts[0].lower() == ".godot":
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            "Path inside .godot is managed by Godot",
            hint="Do not write inside the .godot directory.",
        )

    exists = resolved.exists()
    if must_exist and not exists:
        raise GdmcpError(
            ErrorCode.NOT_FOUND,
            f"Path not found: {user_path}",
            hint="Check the path and try again.",
        )
    if exists:
        if expect == "file" and not resolved.is_file():
            raise GdmcpError(
                ErrorCode.INVALID_ARGUMENT,
                f"Path is not a file: {user_path}",
                hint="Pass a file path.",
            )
        if expect == "dir" and not resolved.is_dir():
            raise GdmcpError(
                ErrorCode.INVALID_ARGUMENT,
                f"Path is not a directory: {user_path}",
                hint="Pass a directory path.",
            )

    return resolved


def to_res_path(root: Path, path: Path) -> str:
    root_resolved = resolve_project_root(root)
    try:
        resolved = path.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise GdmcpError(
            ErrorCode.INVALID_ARGUMENT,
            f"Cannot resolve path: {path}",
            hint=str(exc),
        ) from exc
    if not resolved.is_relative_to(root_resolved):
        raise GdmcpError(
            ErrorCode.OUTSIDE_PROJECT,
            f"Path is outside project root: {path}",
            hint="Use a path inside the project directory.",
        )
    relative = resolved.relative_to(root_resolved)
    if not relative.parts:
        return "res://"
    return "res://" + relative.as_posix()
