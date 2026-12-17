from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.json_types import JsonObject
from gdmcp.project_settings import ProjectSettingsService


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


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text(
        'config_version=5\n\n[application]\nconfig/name="Test"\n'
    )
    (root / "auto.gd").write_text("extends Node\n")
    return root.resolve()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def service(project: Path, backend: FakeBackend) -> ProjectSettingsService:
    return ProjectSettingsService(Settings(project_path=project), backend)


async def test_project_setting_get_set_and_typed_value(
    project: Path, backend: FakeBackend, service: ProjectSettingsService
) -> None:
    await service.get_project_setting("application/config/name")
    assert backend.calls[-1][1:] == (
        "get_project_setting",
        {"key": "application/config/name"},
    )
    await service.set_project_setting(
        "display/window/size/viewport_width",
        640,
    )
    assert backend.calls[-1][1:] == (
        "set_project_setting",
        {"key": "display/window/size/viewport_width", "value": 640},
    )
    await service.set_project_setting(
        "some/vector",
        {"type": "Vector2", "value": [1, 2]},
    )
    assert backend.calls[-1][2]["value"] == {"type": "Vector2", "value": [1.0, 2.0]}
    for key in ("", " application/config/name", "config_version", "bad\x00key"):
        with pytest.raises(GdmcpError) as exc:
            await service.get_project_setting(key)
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_input_action_validation_and_normalization(
    project: Path, backend: FakeBackend, service: ProjectSettingsService
) -> None:
    await service.set_input_action(
        "jump",
        [
            {"type": "key", "key": "Space"},
            {"type": "key", "key": "J", "physical": False, "shift": True},
            {"type": "mouse_button", "button": "LEFT"},
            {"type": "joypad_button", "button": 1},
            {"type": "joypad_motion", "axis": 0, "value": 2},
        ],
        deadzone=0.25,
    )
    assert backend.calls[-1][1:] == (
        "set_input_action",
        {
            "action": "jump",
            "deadzone": 0.25,
            "events": [
                {"type": "key", "key": "Space", "physical": True},
                {"type": "key", "key": "J", "physical": False, "shift": True},
                {"type": "mouse_button", "button": "left"},
                {"type": "joypad_button", "button": 1},
                {"type": "joypad_motion", "axis": 0, "value": 1.0},
            ],
        },
    )
    await service.get_input_action("jump")
    assert backend.calls[-1][1:] == ("get_input_action", {"action": "jump"})
    await service.remove_input_action("jump")
    assert backend.calls[-1][1:] == ("remove_input_action", {"action": "jump"})
    for action in ("", "bad\x00action"):
        with pytest.raises(GdmcpError) as exc:
            await service.set_input_action(action, [])
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for events in (
        "not-a-list",
        [{"type": "unknown"}],
        [{"type": "key", "key": ""}],
        [{"type": "key", "key": "Space", "physical": "yes"}],
        [{"type": "mouse_button", "button": 0}],
        [{"type": "mouse_button", "button": "side"}],
        [{"type": "joypad_button", "button": -1}],
        [{"type": "joypad_motion", "axis": -1, "value": 1}],
        [{"type": "joypad_motion", "axis": 0, "value": "x"}],
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.set_input_action("jump", events)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    for deadzone in (-0.1, 1.1, True, "0.5"):
        with pytest.raises(GdmcpError) as exc:
            await service.set_input_action("jump", [], deadzone=deadzone)  # type: ignore[arg-type]
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT


async def test_autoload_validation_and_calls(
    project: Path, backend: FakeBackend, service: ProjectSettingsService
) -> None:
    await service.set_autoload("Game", "auto.gd", enabled=False)
    assert backend.calls[-1][1:] == (
        "set_autoload",
        {"name": "Game", "path": "res://auto.gd", "enabled": False},
    )
    await service.list_autoloads()
    assert backend.calls[-1][1:] == ("list_autoloads", {})
    await service.remove_autoload("Game")
    assert backend.calls[-1][1:] == ("remove_autoload", {"name": "Game"})
    for name in ("", "1Game", "Bad-Name", "Bad/Name"):
        with pytest.raises(GdmcpError) as exc:
            await service.set_autoload(name, "auto.gd")
        assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.set_autoload("Game", "missing.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    (project / "auto.txt").write_text("x")
    with pytest.raises(GdmcpError) as exc:
        await service.set_autoload("Game", "auto.txt")
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.set_autoload("Game", "auto.gd", enabled="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
