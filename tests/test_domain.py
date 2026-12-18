from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.domain import DomainService
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.json_types import JsonObject


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str, JsonObject]] = []

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        self.calls.append((project_root, method, params or {}))
        return {"method": method}

    async def close(self) -> None:
        pass


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    return root.resolve()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def service(project: Path, backend: FakeBackend) -> DomainService:
    return DomainService(Settings(project_path=project), backend)


async def test_material_and_shader_helpers(
    project: Path, backend: FakeBackend, service: DomainService
) -> None:
    result = await service.create_material(
        "materials/red.tres",
        "StandardMaterial3D",
        {"albedo_color": "#ff0000", "metallic": 0.5},
    )
    assert result["method"] == "create_resource"
    method, params = backend.calls[-1][1:]
    assert method == "create_resource"
    assert params["resource_type"] == "StandardMaterial3D"
    assert params["path"] == "res://materials/red.tres"
    assert params["properties"]["albedo_color"] == "#ff0000"

    shader = await service.create_shader("shaders/flash.gdshader", "shader_type canvas_item;\n")
    assert shader["path"] == "res://shaders/flash.gdshader"
    assert shader["created"] is True
    assert (project / "shaders" / "flash.gdshader").read_text().startswith("shader_type")
    with pytest.raises(GdmcpError) as exc:
        await service.create_shader("shaders/flash.gdshader", "x")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for kwargs in (
        {"path": "bad.txt", "code": "x"},
        {"path": "shaders/empty.gdshader", "code": ""},
        {"path": "../escape.gdshader", "code": "x"},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.create_shader(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.OUTSIDE_PROJECT)


async def test_animation_helper_validation(
    project: Path, backend: FakeBackend, service: DomainService
) -> None:
    result = await service.create_animation(
        "animations/walk.tres",
        [
            {
                "type": "position_3d",
                "path": "Player:position",
                "keys": [
                    {"time": 0.0, "value": [0, 0, 0]},
                    {"time": 1.0, "value": [1, 0, 0], "transition": 0.5},
                ],
            }
        ],
        length=2.0,
        loop_mode="linear",
    )
    assert result["method"] == "create_animation"
    params = backend.calls[-1][2]
    assert params["length"] == 2.0
    assert params["loop_mode"] == "linear"
    tracks = params["tracks"]
    assert isinstance(tracks, list)
    assert tracks[0]["keys"][1]["time"] == 1.0

    for kwargs in (
        {"path": "animations/bad.tres", "tracks": "x"},
        {"path": "animations/bad.tres", "tracks": [{"type": "bad", "path": "x", "keys": []}]},
        {"path": "animations/bad.tres", "tracks": [{"type": "value", "path": "", "keys": []}]},
        {"path": "animations/bad.tres", "tracks": [{"type": "value", "path": "x", "keys": [{"time": -1, "value": 1}]}]},
        {"path": "animations/bad.tres", "tracks": [], "loop_mode": "bad"},
        {"path": "animations/bad.tres", "tracks": [], "length": 0},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.create_animation(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_audio_bus_and_theme_helpers(
    project: Path, backend: FakeBackend, service: DomainService
) -> None:
    await service.list_audio_buses()
    assert backend.calls[-1][1] == "list_audio_buses"
    await service.set_audio_bus("SFX", volume_db=-6, mute=False, solo=True, send="Master")
    assert backend.calls[-1][1:] == (
        "set_audio_bus",
        {"name": "SFX", "volume_db": -6.0, "mute": False, "solo": True, "send": "Master"},
    )
    for kwargs in (
        {"name": ""},
        {"name": "SFX", "volume_db": float("nan")},
        {"name": "SFX", "mute": "yes"},
        {"name": "SFX", "send": ""},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.set_audio_bus(**kwargs)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    await service.create_theme(
        "ui/theme.tres",
        [
            {"kind": "color", "theme_type": "Button", "name": "font_color", "value": "#ff0000"},
            {"kind": "font_size", "theme_type": "Button", "name": "font_size", "value": 24},
        ],
    )
    assert backend.calls[-1][1] == "create_theme"
    assert len(backend.calls[-1][2]["properties"]) == 2
    (project / "ui").mkdir()
    (project / "ui" / "theme.tres").write_text("[gd_resource]")
    await service.edit_theme(
        "ui/theme.tres",
        [{"kind": "constant", "theme_type": "Button", "name": "outline_size", "value": 2}],
    )
    assert backend.calls[-1][1] == "edit_theme"
    for entry in (
        {"kind": "bad", "theme_type": "Button", "name": "x", "value": 1},
        {"kind": "color", "theme_type": "", "name": "x", "value": 1},
        {"kind": "color", "theme_type": "Button", "name": "x"},
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.create_theme("ui/bad.tres", [entry])
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.edit_theme("ui/missing.tres", [])
    assert exc.value.code is ErrorCode.NOT_FOUND
