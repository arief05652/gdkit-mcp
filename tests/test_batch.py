from pathlib import Path

import pytest

from gdmcp.batch import BatchService
from gdmcp.config import Settings
from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.json_types import JsonObject


class FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[Path, str, JsonObject]] = []
        self.status: JsonObject = {"has_scene": False, "scene_path": None, "dirty": False}
        self.fail_on: tuple[str, str] | None = None

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        payload = params or {}
        self.calls.append((project_root, method, payload))
        if method == "get_scene_status":
            return dict(self.status)
        if self.fail_on is not None:
            fail_method, fail_node = self.fail_on
            if method == fail_method and payload.get("node_path") == fail_node:
                raise GdmcpError(ErrorCode.NOT_FOUND, "boom")
        return {"method": method}

    async def close(self) -> None:
        pass


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "project.godot").write_text('config_version=5\n[application]\nconfig/name="Test"\n')
    (root / "a.tscn").write_text("A-OLD")
    (root / "b.tscn").write_text("B-OLD")
    return root.resolve()


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend()


@pytest.fixture
def service(project: Path, backend: FakeBackend) -> BatchService:
    return BatchService(Settings(project_path=project), backend)


async def test_batch_edit_multiple_scenes_and_undo(
    project: Path, backend: FakeBackend, service: BatchService
) -> None:
    result = await service.batch_edit(
        [
            {
                "path": "a.tscn",
                "operations": [
                    {"op": "set_node_property", "node_path": ".", "name": "position", "value": [1, 2]},
                    {"op": "rename_node", "node_path": "Old", "new_name": "New"},
                ],
            },
            {
                "path": "b.tscn",
                "operations": [{"op": "remove_node", "node_path": "Extra"}],
            },
        ]
    )
    assert result["ok"] is True
    assert result["saved"] is True
    methods = [call[1] for call in backend.calls]
    assert methods.count("open_scene") == 2
    assert methods.count("save_scene") == 2
    assert methods.index("open_scene") < methods.index("set_node_property")
    assert methods.count("set_node_property") == 1
    assert methods.count("rename_node") == 1
    assert methods.count("remove_node") == 1

    (project / "a.tscn").write_text("A-CHANGED")
    (project / "b.tscn").write_text("B-CHANGED")
    undone = await service.undo_last_batch()
    assert undone["undone"] is True
    assert undone["restored"] == ["res://a.tscn", "res://b.tscn"]
    assert (project / "a.tscn").read_text() == "A-OLD"
    assert (project / "b.tscn").read_text() == "B-OLD"
    assert backend.calls[-1][1] == "close_scene"
    with pytest.raises(GdmcpError) as exc:
        await service.undo_last_batch()
    assert exc.value.code is ErrorCode.NOT_FOUND


async def test_batch_edit_rolls_back_on_failure(
    project: Path, backend: FakeBackend, service: BatchService
) -> None:
    backend.status = {"has_scene": True, "scene_path": "res://a.tscn", "dirty": False}
    backend.fail_on = ("set_node_property", "Bad")
    with pytest.raises(GdmcpError) as exc:
        await service.batch_edit(
            [
                {
                    "path": "a.tscn",
                    "operations": [
                        {"op": "set_node_property", "node_path": "Good", "name": "x", "value": 1}
                    ],
                },
                {
                    "path": "b.tscn",
                    "operations": [
                        {"op": "set_node_property", "node_path": "Bad", "name": "x", "value": 1}
                    ],
                },
            ]
        )
    assert exc.value.code is ErrorCode.NOT_FOUND
    assert exc.value.hint is not None and "Batch rolled back." in exc.value.hint
    assert (project / "a.tscn").read_text() == "A-OLD"
    assert (project / "b.tscn").read_text() == "B-OLD"
    assert backend.calls[-1][1] == "open_scene"
    assert backend.calls[-1][2] == {"path": "res://a.tscn", "discard": True}


async def test_batch_edit_validation(
    project: Path, backend: FakeBackend, service: BatchService
) -> None:
    backend.status = {"has_scene": True, "scene_path": "res://a.tscn", "dirty": True}
    with pytest.raises(GdmcpError) as exc:
        await service.batch_edit(
            [{"path": "a.tscn", "operations": [{"op": "remove_node", "node_path": "X"}]}]
        )
    assert exc.value.code is ErrorCode.INVALID_ARGUMENT
    assert exc.value.hint is not None and "save_scene" in exc.value.hint

    backend.status = {"has_scene": False, "scene_path": None, "dirty": False}
    for edits in (
        [],
        [{"path": "a.tscn", "operations": []}],
        [{"path": "a.tscn", "operations": [{"op": "bad"}]}],
        [{"path": "a.tscn", "operations": [{"op": "remove_node", "node_path": "X", "extra": 1}]}],
        [{"path": "missing.tscn", "operations": [{"op": "remove_node", "node_path": "X"}]}],
        [
            {"path": "a.tscn", "operations": [{"op": "remove_node", "node_path": "X"}]},
            {"path": "a.tscn", "operations": [{"op": "remove_node", "node_path": "Y"}]},
        ],
    ):
        with pytest.raises(GdmcpError) as exc:
            await service.batch_edit(edits)  # type: ignore[arg-type]
        assert exc.value.code in (ErrorCode.INVALID_ARGUMENT, ErrorCode.NOT_FOUND)
