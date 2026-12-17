from pathlib import Path

import pytest

from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.godot import GodotVersion
from gdmcp.json_types import JsonObject
from gdmcp.process import CommandResult
from gdmcp.uid import UidService


class FakeBackend:
    def __init__(self, uid: str | None = None) -> None:
        self.calls: list[tuple[Path, str, JsonObject]] = []
        self.uid = uid

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        self.calls.append((project_root, method, params or {}))
        if method == "get_uid":
            return {"path": (params or {}).get("path"), "uid": self.uid}
        return {"method": method}

    async def status(self, project_root: Path) -> JsonObject:
        del project_root
        return {"running": False}

    async def statuses(self) -> list[JsonObject]:
        return []

    async def close(self) -> None:
        return None


def _set_version(monkeypatch: pytest.MonkeyPatch, minor: int) -> None:
    async def detect(binary: str, *, timeout: float) -> GodotVersion:
        del timeout
        return GodotVersion(binary=binary, raw=f"4.{minor}.stable", major=4, minor=minor, patch=None)

    monkeypatch.setattr("gdmcp.uid.resolve_godot_binary", lambda configured: "/fake/godot")
    monkeypatch.setattr("gdmcp.uid.detect_godot_version", detect)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text("config_version=5\n")
    return root.resolve()


async def test_get_uid_uses_daemon_and_file_fallback(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_version(monkeypatch, 8)
    (project / "player.gd").write_text("extends Node\n")
    (project / "player.gd.uid").write_text("uid://fallback123\n")
    (project / "bad.cs").write_text("class X {}")
    (project / "scene.tscn").write_text(
        '[gd_scene format=3 uid="uid://scene456"]\n[node name="Root" type="Node"]\n'
    )
    backend = FakeBackend(uid="uid://daemon789")
    service = UidService(Settings(project_path=project), backend)

    from_daemon = await service.get_uid("player.gd")
    assert from_daemon["uid"] == "uid://daemon789"
    assert backend.calls[-1][1:] == ("get_uid", {"path": "res://player.gd"})

    backend.uid = None
    from_sidecar = await service.get_uid("player.gd")
    assert from_sidecar["uid"] == "uid://fallback123"

    from_header = await service.get_uid("scene.tscn")
    assert from_header["uid"] == "uid://scene456"

    with pytest.raises(GdmcpError) as exc:
        await service.get_uid("missing.gd")
    assert exc.value.code is ErrorCode.NOT_FOUND
    with pytest.raises(GdmcpError) as exc:
        await service.get_uid("../outside.gd")
    assert exc.value.code is ErrorCode.OUTSIDE_PROJECT
    with pytest.raises(GdmcpError) as exc:
        await service.get_uid("bad.cs")
    assert exc.value.code is ErrorCode.UNSUPPORTED_LANGUAGE


async def test_uid_tools_require_godot_44(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_version(monkeypatch, 3)
    (project / "player.gd").write_text("extends Node\n")
    service = UidService(Settings(project_path=project), FakeBackend())
    with pytest.raises(GdmcpError) as exc:
        await service.get_uid("player.gd")
    assert exc.value.code is ErrorCode.UNSUPPORTED_VERSION
    with pytest.raises(GdmcpError) as exc:
        await service.update_project_uids()
    assert exc.value.code is ErrorCode.UNSUPPORTED_VERSION


async def test_update_project_uids_dry_run_and_apply(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set_version(monkeypatch, 8)
    (project / "a.gd").write_text("extends Node\n")
    (project / "b.gd").write_text("extends Node\n")
    (project / "b.gd.uid").write_text("uid://b123\n")
    (project / "scene.tscn").write_text("[gd_scene format=3]\n[node name=\"Root\" type=\"Node\"]\n")
    (project / "with_uid.tscn").write_text(
        '[gd_scene format=3 uid="uid://scene123"]\n[node name="Root" type="Node"]\n'
    )
    service = UidService(Settings(project_path=project), FakeBackend())

    dry = await service.update_project_uids()
    assert dry["dry_run"] is True
    missing = dry["missing_uids"]
    assert isinstance(missing, list)
    assert missing == ["res://a.gd", "res://scene.tscn"]
    assert dry["count"] == 2
    assert not (project / "a.gd.uid").exists()

    calls: list[list[str]] = []

    async def fake_run_command(args: list[str], **kwargs: object) -> CommandResult:
        del kwargs
        calls.append(list(args))
        if "--script" in args:
            return CommandResult(0, 'Godot\nGDMCP_UIDS:["uid://scene789"]\n', "")
        (project / "a.gd.uid").write_text("uid://new123\n")
        return CommandResult(0, "imported", "")

    monkeypatch.setattr("gdmcp.uid.run_command", fake_run_command)
    applied = await service.update_project_uids(dry_run=False)
    assert calls[0][-4] == "--script"
    assert calls[0][-3].endswith("uid_gen.gd")
    assert calls[0][-2:] == ["--", "1"]
    assert calls[-1] == [
        "/fake/godot",
        "--headless",
        "--path",
        str(project),
        "--import",
    ]
    assert applied["ok"] is True
    assert applied["dry_run"] is False
    assert applied["updated"] == ["res://a.gd", "res://scene.tscn"]
    assert applied["missing_uids_after"] == []
    assert applied["updated_count"] == 2
    scene_text = (project / "scene.tscn").read_text()
    assert '[gd_scene format=3 uid="uid://scene789"]' in scene_text

    with pytest.raises(GdmcpError) as exc:
        await service.update_project_uids(dry_run="yes")  # type: ignore[arg-type]
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    with pytest.raises(GdmcpError) as exc:
        await service.update_project_uids(timeout=0)
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT

    (project / "broken_scene.tscn").write_text("[gd_scene format=3]\n")

    async def bad_helper(args: list[str], **kwargs: object) -> CommandResult:
        del args, kwargs
        return CommandResult(1, "", "helper failed")

    monkeypatch.setattr("gdmcp.uid.run_command", bad_helper)
    with pytest.raises(GdmcpError) as exc:
        await service.update_project_uids(dry_run=False)
    assert exc.value.code is ErrorCode.GODOT_ERROR
