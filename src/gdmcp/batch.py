from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .config import Settings
from .daemon import DaemonBackend
from .errors import ErrorCode, GdmcpError
from .files import atomic_write_bytes
from .json_types import JsonObject, JsonValue
from .paths import resolve_project_path, to_res_path
from .project import require_project_root, resolve_root
from .scene import SCENE_EXTENSIONS, SceneService

_OPERATION_KEYS: dict[str, set[str]] = {
    "set_node_property": {"node_path", "name", "value"},
    "set_node_properties": {"updates"},
    "add_node": {"nodes"},
    "remove_node": {"node_path"},
    "rename_node": {"node_path", "new_name"},
    "duplicate_node": {"node_path", "new_name", "parent"},
    "reparent_node": {"node_path", "new_parent", "new_name", "keep_global_transform"},
    "attach_script": {"node_path", "script_path"},
    "add_node_group": {"node_path", "group", "persistent"},
    "remove_node_group": {"node_path", "group"},
    "connect_signal": {
        "source_path",
        "signal_name",
        "target_path",
        "method_name",
        "persistent",
        "deferred",
    },
    "disconnect_signal": {"source_path", "signal_name", "target_path", "method_name"},
    "instantiate_scene": {"scene_path", "parent", "name", "properties"},
}


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


class BatchService:
    def __init__(self, settings: Settings, manager: DaemonBackend) -> None:
        self._settings = settings
        self._manager = manager
        self._scene = SceneService(settings, manager)
        self._undo: dict[Path, dict[str, Any]] = {}

    def _root(self, project_path: str | None) -> Path:
        return require_project_root(resolve_root(self._settings, project_path))

    def _validate_operation(self, raw: object, index: int) -> tuple[str, Mapping[str, object]]:
        if not isinstance(raw, Mapping):
            raise _invalid(f"operations[{index}] must be an object")
        operation = raw
        op = operation.get("op")
        if not isinstance(op, str) or op not in _OPERATION_KEYS:
            allowed = ", ".join(sorted(_OPERATION_KEYS))
            raise _invalid(
                f"operations[{index}].op is not supported: {op!r}",
                hint=f"Use one of: {allowed}.",
            )
        allowed_keys = {"op"} | _OPERATION_KEYS[op]
        extra = sorted(set(operation) - allowed_keys)
        if extra:
            raise _invalid(
                f"Unexpected key(s) in operations[{index}]: {', '.join(extra)}",
                hint=f"Allowed keys for {op}: {', '.join(sorted(_OPERATION_KEYS[op]))}.",
            )
        return op, operation

    async def _apply_operation(
        self,
        root: Path,
        op: str,
        operation: Mapping[str, object],
    ) -> None:
        project_path = str(root)
        if op == "set_node_property":
            await self._scene.set_node_property(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("name"),  # type: ignore[arg-type]
                operation.get("value"),
                project_path,
            )
        elif op == "set_node_properties":
            await self._scene.set_node_properties(
                operation.get("updates"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "add_node":
            await self._scene.add_node(
                operation.get("nodes"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "remove_node":
            await self._scene.remove_node(
                operation.get("node_path"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "rename_node":
            await self._scene.rename_node(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("new_name"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "duplicate_node":
            await self._scene.duplicate_node(
                operation.get("node_path"),  # type: ignore[arg-type]
                project_path,
                new_name=operation.get("new_name"),  # type: ignore[arg-type]
                parent=operation.get("parent"),  # type: ignore[arg-type]
            )
        elif op == "reparent_node":
            await self._scene.reparent_node(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("new_parent"),  # type: ignore[arg-type]
                project_path,
                new_name=operation.get("new_name"),  # type: ignore[arg-type]
                keep_global_transform=operation.get("keep_global_transform", True),  # type: ignore[arg-type]
            )
        elif op == "attach_script":
            await self._scene.attach_script(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("script_path"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "add_node_group":
            await self._scene.add_node_group(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("group"),  # type: ignore[arg-type]
                project_path,
                persistent=operation.get("persistent", True),  # type: ignore[arg-type]
            )
        elif op == "remove_node_group":
            await self._scene.remove_node_group(
                operation.get("node_path"),  # type: ignore[arg-type]
                operation.get("group"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "connect_signal":
            await self._scene.connect_signal(
                operation.get("source_path"),  # type: ignore[arg-type]
                operation.get("signal_name"),  # type: ignore[arg-type]
                operation.get("target_path"),  # type: ignore[arg-type]
                operation.get("method_name"),  # type: ignore[arg-type]
                project_path,
                persistent=operation.get("persistent", True),  # type: ignore[arg-type]
                deferred=operation.get("deferred", False),  # type: ignore[arg-type]
            )
        elif op == "disconnect_signal":
            await self._scene.disconnect_signal(
                operation.get("source_path"),  # type: ignore[arg-type]
                operation.get("signal_name"),  # type: ignore[arg-type]
                operation.get("target_path"),  # type: ignore[arg-type]
                operation.get("method_name"),  # type: ignore[arg-type]
                project_path,
            )
        elif op == "instantiate_scene":
            await self._scene.instantiate_scene(
                operation.get("scene_path"),  # type: ignore[arg-type]
                project_path,
                parent=operation.get("parent", "."),  # type: ignore[arg-type]
                name=operation.get("name"),  # type: ignore[arg-type]
                properties=operation.get("properties"),  # type: ignore[arg-type]
            )

    async def _restore_daemon(self, root: Path, original_scene: str | None) -> None:
        try:
            if original_scene:
                await self._manager.request(
                    root,
                    "open_scene",
                    {"path": original_scene, "discard": True},
                )
            else:
                await self._manager.request(root, "close_scene", {"discard": True})
        except GdmcpError:
            pass

    async def batch_edit(
        self,
        edits: Sequence[Mapping[str, object]],
        project_path: str | None = None,
    ) -> JsonObject:
        root = self._root(project_path)
        if isinstance(edits, (str, bytes)) or not isinstance(edits, Sequence) or not edits:
            raise _invalid("edits must be a non-empty list")
        plans: list[tuple[Path, str, list[tuple[str, Mapping[str, object]]]]] = []
        seen: set[str] = set()
        for index, raw_edit in enumerate(edits):
            if not isinstance(raw_edit, Mapping):
                raise _invalid(f"edits[{index}] must be an object")
            edit = raw_edit
            extra = sorted(set(edit) - {"path", "operations"})
            if extra:
                raise _invalid(
                    f"Unexpected key(s) in edits[{index}]: {', '.join(extra)}",
                    hint="Use path and operations.",
                )
            raw_path = edit.get("path")
            if not isinstance(raw_path, str) or not raw_path:
                raise _invalid(f"edits[{index}].path must be a non-empty string")
            resolved = resolve_project_path(
                root,
                raw_path,
                must_exist=True,
                expect="file",
                deny_godot_dir=True,
            )
            if resolved.suffix.lower() not in SCENE_EXTENSIONS:
                allowed = ", ".join(sorted(SCENE_EXTENSIONS))
                raise _invalid(
                    f"Unsupported scene extension: {resolved.suffix or '<none>'}",
                    hint=f"Allowed extensions: {allowed}.",
                )
            res_path = to_res_path(root, resolved)
            if res_path in seen:
                raise _invalid(
                    f"Duplicate scene in batch: {res_path}",
                    hint="Combine operations for the same scene into one edit.",
                )
            seen.add(res_path)
            raw_operations = edit.get("operations")
            if (
                isinstance(raw_operations, (str, bytes))
                or not isinstance(raw_operations, Sequence)
                or not raw_operations
            ):
                raise _invalid(f"edits[{index}].operations must be a non-empty list")
            operations = [
                self._validate_operation(raw_op, op_index)
                for op_index, raw_op in enumerate(raw_operations)
            ]
            plans.append((resolved, res_path, operations))

        status = await self._manager.request(root, "get_scene_status", {})
        original_scene_raw = status.get("scene_path")
        original_scene = original_scene_raw if isinstance(original_scene_raw, str) else None
        if status.get("dirty") is True:
            raise _invalid(
                "Current scene has unsaved changes",
                hint="Call save_scene before running a batch edit.",
            )
        snapshots: dict[Path, bytes] = {}
        for resolved, _, _ in plans:
            try:
                snapshots[resolved] = resolved.read_bytes()
            except OSError as exc:
                raise GdmcpError(
                    ErrorCode.GODOT_ERROR,
                    f"Cannot read scene for rollback: {resolved}: {exc}",
                    hint="Check file permissions and try again.",
                ) from exc

        scene_summaries: list[JsonValue] = []
        try:
            for _, res_path, operations in plans:
                await self._scene.open_scene(res_path, str(root), discard=False)
                for op, operation in operations:
                    await self._apply_operation(root, op, operation)
                await self._scene.save_scene(str(root))
                scene_summaries.append(
                    {
                        "path": res_path,
                        "operations": len(operations),
                        "saved": True,
                    }
                )
        except Exception as exc:
            for resolved, data in snapshots.items():
                try:
                    atomic_write_bytes(resolved, data)
                except GdmcpError:
                    pass
            await self._restore_daemon(root, original_scene)
            if isinstance(exc, GdmcpError):
                hint = f"{exc.hint} Batch rolled back." if exc.hint else "Batch rolled back."
                raise GdmcpError(exc.code, exc.message, hint=hint) from exc
            raise

        restored_paths = [res_path for _, res_path, _ in plans]
        self._undo[root] = {
            "snapshots": snapshots,
            "original_scene": original_scene,
            "paths": restored_paths,
        }
        return {
            "ok": True,
            "scenes": scene_summaries,
            "saved": True,
            "undo_available": True,
        }

    async def undo_last_batch(self, project_path: str | None = None) -> JsonObject:
        root = self._root(project_path)
        record = self._undo.get(root)
        if record is None:
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                "No batch edit available to undo",
                hint="Run batch_edit first in this server session.",
            )
        snapshots: dict[Path, bytes] = record["snapshots"]
        for resolved, data in snapshots.items():
            atomic_write_bytes(resolved, data)
        await self._restore_daemon(root, record.get("original_scene"))
        del self._undo[root]
        return {
            "undone": True,
            "restored": record["paths"],
        }
