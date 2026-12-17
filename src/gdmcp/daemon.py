import asyncio
import json
import logging
import os
import secrets
import socket
from pathlib import Path
from typing import Protocol, cast

from .config import Settings
from .errors import ErrorCode, GdmcpError
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject
from .lock import ProjectLock
from .output import OutputBuffer
from .paths import resolve_project_root
from .process import ManagedProcess

PROTOCOL_VERSION = 1
MAX_MESSAGE_BYTES = 16 * 1024 * 1024
_DAEMON_SCRIPT = Path(__file__).resolve().parent / "daemon.gd"
logger = logging.getLogger(__name__)


class _DaemonDisconnected(Exception):
    pass


class DaemonBackend(Protocol):
    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject: ...

    async def status(self, project_root: Path) -> JsonObject: ...

    async def statuses(self) -> list[JsonObject]: ...

    async def close(self) -> None: ...


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _daemon_error(error: object) -> GdmcpError:
    if not isinstance(error, dict):
        return GdmcpError(ErrorCode.GODOT_ERROR, "Daemon returned a malformed error")
    mapping = cast(dict[str, object], error)
    code_raw = mapping.get("code")
    code = ErrorCode.GODOT_ERROR
    if isinstance(code_raw, str):
        try:
            code = ErrorCode(code_raw)
        except ValueError:
            code = ErrorCode.GODOT_ERROR
    message_raw = mapping.get("message")
    message = (
        message_raw
        if isinstance(message_raw, str) and message_raw
        else "Godot daemon request failed"
    )
    hint_raw = mapping.get("hint")
    hint = hint_raw if isinstance(hint_raw, str) and hint_raw else None
    return GdmcpError(code, message, hint=hint)


class GodotDaemon:
    """Persistent headless Godot daemon bound to one project."""

    def __init__(
        self,
        project_root: Path,
        settings: Settings,
        *,
        binary: str | None = None,
        daemon_script: Path | None = None,
    ) -> None:
        self.project_root = resolve_project_root(project_root)
        self._settings = settings
        self._binary = binary
        self._daemon_script = daemon_script or _DAEMON_SCRIPT
        self._project_lock = ProjectLock(self.project_root)
        self._request_lock = asyncio.Lock()
        self._process: ManagedProcess | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._token: str | None = None
        self._port: int | None = None
        self._next_id = 1
        self._handshake: JsonObject | None = None
        self._last_output = ""
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def handshake(self) -> JsonObject | None:
        return self._handshake

    @property
    def last_output(self) -> str:
        return self._tail_output()

    async def request(self, method: str, params: JsonObject | None = None) -> JsonObject:
        if self._closed:
            raise GdmcpError(
                ErrorCode.DAEMON_UNAVAILABLE,
                "Godot daemon client is closed",
                hint="Start a new request through the server.",
            )
        payload = params if params is not None else {}
        async with self._request_lock:
            await self._ensure_connected()
            try:
                return await self._request_with_timeout(method, payload)
            except _DaemonDisconnected:
                pass
            # First try to keep the same daemon process and its working copy.
            if await self._try_reconnect_existing():
                try:
                    return await self._request_with_timeout(method, payload)
                except _DaemonDisconnected:
                    pass
            await self._stop_process()
            await self._ensure_connected()
            try:
                return await self._request_with_timeout(method, payload)
            except _DaemonDisconnected as second:
                tail = self._tail_output()
                await self._stop_process()
                detail = f" ({tail})" if tail else ""
                raise GdmcpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    f"Godot daemon disconnected during {method!r}: {second}{detail}",
                    hint="The daemon was restarted; check project files and retry.",
                ) from second

    async def status(self) -> JsonObject:
        if self._process is None or not self._process.is_running:
            return {
                "running": False,
                "pid": None,
                "project_path": str(self.project_root),
                "closed": self._closed,
            }
        info: JsonObject = {}
        try:
            info = await self.request("hello", {})
        except GdmcpError:
            if self._process is None or not self._process.is_running:
                return {
                    "running": False,
                    "pid": None,
                    "project_path": str(self.project_root),
                    "closed": self._closed,
                }
            info = dict(self._handshake) if self._handshake is not None else {}
        result: JsonObject = dict(info)
        result.update(
            {
                "running": True,
                "pid": self.pid,
                "project_path": str(self.project_root),
                "closed": self._closed,
            }
        )
        return result

    async def close(self) -> None:
        if self._closed and self._process is None and not self._project_lock.held:
            return
        self._closed = True
        async with self._request_lock:
            await self._send_shutdown()
            await self._stop_process()
            self._project_lock.release()

    async def _send_shutdown(self) -> None:
        if (
            self._process is None
            or not self._process.is_running
            or self._reader is None
            or self._writer is None
        ):
            return
        try:
            await asyncio.wait_for(self._request_once("shutdown", {}), timeout=1.0)
        except (GdmcpError, TimeoutError, _DaemonDisconnected, ConnectionError, OSError):
            return
        process = self._process
        if process is not None and process.is_running:
            try:
                await process.wait(timeout=1.0)
            except GdmcpError:
                pass

    async def _ensure_connected(self) -> None:
        if (
            self._process is not None
            and self._process.is_running
            and self._writer is not None
            and not self._writer.is_closing()
            and self._reader is not None
            and not self._reader.at_eof()
        ):
            return
        if await self._try_reconnect_existing():
            return
        if self._process is not None:
            await self._stop_process()
        await self._start()

    async def _try_reconnect_existing(self) -> bool:
        if (
            self._process is None
            or not self._process.is_running
            or self._port is None
            or self._token is None
        ):
            return False
        await self._drop_connection()
        try:
            await self._connect_once(
                self._port,
                self._token,
                timeout=min(self._settings.request_timeout, 5.0),
            )
        except (GdmcpError, TimeoutError, OSError, _DaemonDisconnected):
            await self._drop_connection()
            return False
        return True

    async def _start(self) -> None:
        logger.debug("starting daemon for %s", self.project_root)
        if not (self.project_root / "project.godot").is_file():
            raise GdmcpError(
                ErrorCode.NOT_FOUND,
                f"Not a Godot project: {self.project_root}",
                hint="Pass a directory containing project.godot.",
            )
        binary = self._binary or resolve_godot_binary(self._settings.godot_bin)
        self._binary = binary
        await detect_godot_version(binary, timeout=self._settings.request_timeout)
        if not self._daemon_script.is_file():
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Daemon script not found: {self._daemon_script}",
                hint="Reinstall gdmcp.",
            )
        self._project_lock.acquire()
        try:
            token = secrets.token_urlsafe(32)
            port = _free_port()
            env = dict(os.environ)
            env["GDMCP_DAEMON_TOKEN"] = token
            env["GDMCP_DAEMON_PORT"] = str(port)
            buffer = OutputBuffer(
                max_bytes=self._settings.max_output_bytes,
                max_lines=self._settings.max_output_lines,
            )
            args = [
                binary,
                "--headless",
                "--path",
                str(self.project_root),
                "--script",
                str(self._daemon_script),
            ]
            process = await ManagedProcess.start(
                args,
                buffer=buffer,
                cwd=self.project_root,
                env=env,
            )
            self._process = process
            self._token = token
            self._port = port
            self._handshake = None
            await self._connect_with_retry(process, port, token)
        except BaseException:
            await self._stop_process()
            self._project_lock.release()
            raise

    async def _connect_once(self, port: int, token: str, *, timeout: float) -> None:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port, limit=MAX_MESSAGE_BYTES),
                timeout=timeout,
            )
        except (OSError, TimeoutError) as exc:
            raise _DaemonDisconnected(f"connect failed: {exc}") from exc
        self._reader = reader
        self._writer = writer
        self._token = token
        try:
            info = await asyncio.wait_for(
                self._request_once("hello", {}),
                timeout=timeout,
            )
            protocol = info.get("protocol")
            if protocol != PROTOCOL_VERSION:
                raise GdmcpError(
                    ErrorCode.UNSUPPORTED_VERSION,
                    f"Unsupported daemon protocol: {protocol!r}",
                    hint="Update gdmcp and retry.",
                )
            self._handshake = info
        except BaseException:
            await self._drop_connection()
            raise

    async def _connect_with_retry(
        self,
        process: ManagedProcess,
        port: int,
        token: str,
    ) -> None:
        loop = asyncio.get_running_loop()
        timeout = self._settings.request_timeout
        deadline = loop.time() + timeout
        last_error = "connection refused"
        while loop.time() < deadline:
            if not process.is_running:
                tail = self._tail_output()
                detail = f": {tail}" if tail else ""
                raise GdmcpError(
                    ErrorCode.DAEMON_UNAVAILABLE,
                    f"Godot daemon exited with code {process.returncode}{detail}",
                    hint="Check the project for script errors or invalid project.godot.",
                )
            remaining = max(0.05, deadline - loop.time())
            try:
                await self._connect_once(port, token, timeout=min(0.25, remaining))
                return
            except _DaemonDisconnected as exc:
                last_error = str(exc)
            except GdmcpError as exc:
                if exc.code in (ErrorCode.UNAUTHORIZED, ErrorCode.UNSUPPORTED_VERSION):
                    raise
                last_error = str(exc)
            except TimeoutError as exc:
                last_error = str(exc)
            await self._drop_connection()
            await asyncio.sleep(0.05)
        tail = self._tail_output()
        detail = f"; output: {tail}" if tail else ""
        raise GdmcpError(
            ErrorCode.TIMEOUT,
            f"Godot daemon did not become ready within {timeout}s: {last_error}{detail}",
            hint="Increase GDMCP_REQUEST_TIMEOUT or check the Godot binary.",
        )

    async def _request_with_timeout(self, method: str, params: JsonObject) -> JsonObject:
        try:
            return await asyncio.wait_for(
                self._request_once(method, params),
                timeout=self._settings.request_timeout,
            )
        except TimeoutError as exc:
            await self._stop_process()
            raise GdmcpError(
                ErrorCode.TIMEOUT,
                f"Daemon request {method!r} timed out after {self._settings.request_timeout}s",
                hint="The daemon was stopped and will restart on the next request.",
            ) from exc

    async def _request_once(self, method: str, params: JsonObject) -> JsonObject:
        logger.debug("daemon request %s for %s", method, self.project_root)
        reader = self._reader
        writer = self._writer
        token = self._token
        if reader is None or writer is None or token is None:
            raise _DaemonDisconnected("not connected")
        request_id = self._next_id
        self._next_id += 1
        payload: JsonObject = {
            "id": request_id,
            "token": token,
            "method": method,
            "params": params,
        }
        line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        try:
            writer.write(line.encode("utf-8"))
            await writer.drain()
        except (ConnectionError, OSError, RuntimeError) as exc:
            raise _DaemonDisconnected(f"write failed: {exc}") from exc
        try:
            raw = await reader.readline()
        except (ConnectionError, OSError, ValueError, asyncio.LimitOverrunError) as exc:
            raise _DaemonDisconnected(f"read failed: {exc}") from exc
        if not raw:
            raise _DaemonDisconnected("connection closed by daemon")
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _DaemonDisconnected(f"invalid JSON from daemon: {exc}") from exc
        if not isinstance(decoded, dict):
            raise _DaemonDisconnected("daemon response is not an object")
        response = cast(dict[str, object], decoded)
        if response.get("id") != request_id:
            raise _DaemonDisconnected(f"unexpected response id: {response.get('id')!r}")
        if response.get("ok") is True:
            result = response.get("result", {})
            if not isinstance(result, dict):
                raise GdmcpError(ErrorCode.GODOT_ERROR, "Daemon returned a non-object result")
            return cast(JsonObject, result)
        raise _daemon_error(response.get("error"))

    async def _drop_connection(self) -> None:
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _stop_process(self) -> None:
        logger.debug("stopping daemon for %s", self.project_root)
        self._remember_output()
        await self._drop_connection()
        process = self._process
        self._process = None
        self._handshake = None
        if process is not None and process.is_running:
            try:
                await process.stop(grace=self._settings.kill_grace)
            except GdmcpError:
                pass

    def _remember_output(self) -> None:
        process = self._process
        if process is not None:
            self._last_output = self._read_process_output(process)

    def _tail_output(self) -> str:
        process = self._process
        text = self._read_process_output(process) if process is not None else self._last_output
        return text[-2000:]

    @staticmethod
    def _read_process_output(process: ManagedProcess) -> str:
        page = process.buffer.read(0)
        return "\n".join(entry.text for entry in page.entries)


class DaemonManager:
    """Owns daemon instances, one per project root."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._daemons: dict[Path, GodotDaemon] = {}
        self._lock = asyncio.Lock()

    async def get(self, project_root: Path) -> GodotDaemon:
        root = resolve_project_root(project_root)
        async with self._lock:
            daemon = self._daemons.get(root)
            if daemon is None or daemon.closed:
                daemon = GodotDaemon(root, self._settings)
                self._daemons[root] = daemon
            return daemon

    async def request(
        self,
        project_root: Path,
        method: str,
        params: JsonObject | None = None,
    ) -> JsonObject:
        daemon = await self.get(project_root)
        return await daemon.request(method, params)

    async def invalidate_script(self, project_root: Path, res_path: str) -> None:
        root = resolve_project_root(project_root)
        async with self._lock:
            daemon = self._daemons.get(root)
        if daemon is None or daemon.closed:
            return
        try:
            await daemon.request("invalidate_script", {"path": res_path})
        except GdmcpError:
            logger.debug("daemon script cache invalidation failed for %s", res_path)

    async def status(self, project_root: Path) -> JsonObject:
        root = resolve_project_root(project_root)
        async with self._lock:
            daemon = self._daemons.get(root)
        if daemon is None:
            return {
                "running": False,
                "pid": None,
                "project_path": str(root),
                "closed": False,
            }
        return await daemon.status()

    async def statuses(self) -> list[JsonObject]:
        async with self._lock:
            daemons = list(self._daemons.values())
        return [await daemon.status() for daemon in daemons]

    async def close(self) -> None:
        async with self._lock:
            daemons = list(self._daemons.values())
            self._daemons.clear()
        results = await asyncio.gather(
            *(daemon.close() for daemon in daemons),
            return_exceptions=True,
        )
        for result in results:
            if isinstance(result, BaseException):
                raise result
