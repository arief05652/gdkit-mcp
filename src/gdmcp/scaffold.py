import json
from pathlib import Path

from .config import Settings
from .errors import ErrorCode, GdmcpError
from .files import atomic_write_text
from .json_types import JsonObject

_TEMPLATES = frozenset({"empty", "2d", "3d"})

_SCRIPT_BODIES: dict[str, str] = {
    "empty": "extends Node\n\n\nfunc _ready() -> void:\n\tpass\n",
    "2d": (
        "extends Node2D\n\n\n"
        "func _ready() -> void:\n"
        "\tvar label := Label.new()\n"
        '\tlabel.text = "Hello, Godot!"\n'
        "\tlabel.position = Vector2(16, 16)\n"
        "\tadd_child(label)\n"
    ),
    "3d": (
        "extends Node3D\n\n\n"
        "func _ready() -> void:\n"
        "\tvar camera := Camera3D.new()\n"
        "\tcamera.position = Vector3(0, 2, 5)\n"
        "\tadd_child(camera)\n"
        "\tvar light := DirectionalLight3D.new()\n"
        "\tlight.rotation_degrees = Vector3(-45, 30, 0)\n"
        "\tadd_child(light)\n"
        "\tvar mesh := MeshInstance3D.new()\n"
        "\tmesh.mesh = BoxMesh.new()\n"
        "\tadd_child(mesh)\n"
    ),
}
_ROOT_TYPES: dict[str, str] = {"empty": "Node", "2d": "Node2D", "3d": "Node3D"}


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


class ScaffoldService:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def scaffold_project(
        self,
        path: str | None = None,
        name: str | None = None,
        *,
        template: str = "2d",
        overwrite: bool = False,
    ) -> JsonObject:
        if path is None:
            if self._settings.project_path is None:
                raise _invalid(
                    "Project path is required",
                    hint="Pass path or set GDMCP_PROJECT.",
                )
            target = self._settings.project_path
        else:
            if not isinstance(path, str) or not path or "\x00" in path:
                raise _invalid("path must be a non-empty string without NUL characters")
            try:
                target = Path(path).expanduser().resolve(strict=False)
            except (OSError, RuntimeError, ValueError) as exc:
                raise _invalid(f"Cannot resolve path: {path}", hint=str(exc)) from exc
        if not isinstance(template, str) or template not in _TEMPLATES:
            raise _invalid(
                f"Unsupported template: {template!r}",
                hint="Use empty, 2d, or 3d.",
            )
        if not isinstance(overwrite, bool):
            raise _invalid("overwrite must be a boolean")
        if name is None:
            name = target.name
        if not isinstance(name, str) or not name.strip() or "\x00" in name:
            raise _invalid("name must be a non-empty string without NUL characters")
        name = name.strip()
        if target.exists() and not target.is_dir():
            raise _invalid(f"Target path is not a directory: {target}")
        root_type = _ROOT_TYPES[template]
        files: dict[str, str] = {
            "project.godot": (
                "config_version=5\n\n"
                "[application]\n"
                f"config/name={json.dumps(name)}\n"
                'run/main_scene="res://main.tscn"\n\n'
                "[display]\n"
                "window/size/viewport_width=1152\n"
                "window/size/viewport_height=648\n"
            ),
            "main.tscn": (
                "[gd_scene load_steps=2 format=3]\n\n"
                '[ext_resource type="Script" path="res://main.gd" id="1"]\n\n'
                f'[node name="Main" type="{root_type}"]\n'
                'script = ExtResource("1")\n'
            ),
            "main.gd": _SCRIPT_BODIES[template],
        }
        conflicts = [file_name for file_name in files if (target / file_name).exists()]
        if conflicts and not overwrite:
            raise _invalid(
                f"Scaffold would overwrite existing file(s): {', '.join(sorted(conflicts))}",
                hint="Pass overwrite=true to replace them.",
            )
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Cannot create project directory: {exc}",
                hint="Check directory permissions.",
            ) from exc
        for relative, content in files.items():
            atomic_write_text(target / relative, content)
        return {
            "project_path": str(target),
            "name": name,
            "template": template,
            "files": [f"res://{relative}" for relative in files],
            "main_scene": "res://main.tscn",
            "saved": True,
        }
