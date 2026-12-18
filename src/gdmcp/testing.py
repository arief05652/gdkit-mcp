import json
import math
from pathlib import Path
from typing import cast

from .config import MAX_TIMEOUT_SECONDS, Settings
from .errors import ErrorCode, GdmcpError
from .godot import detect_godot_version, resolve_godot_binary
from .json_types import JsonObject
from .paths import resolve_project_path, to_res_path
from .process import run_command
from .project import require_project_root, resolve_root

_SUITE_SOURCE = Path(__file__).resolve().parent / "test_suite.gd"
_RUNNER_SOURCE = Path(__file__).resolve().parent / "test_runner.gd"
_SUITE_TARGET = Path(".godot") / "gdmcp" / "test_suite.gd"
_RUNNER_TARGET = Path(".godot") / "gdmcp" / "test_runner.gd"
_RESULT_MARKER = "GDMCP_TEST_RESULT:"


def _invalid(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_ARGUMENT, message, hint=hint)


def _validate_timeout(value: float | None, default: float) -> float:
    timeout = default if value is None else value
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise _invalid("timeout must be a number")
    timeout = float(timeout)
    if not math.isfinite(timeout) or timeout <= 0:
        raise _invalid(f"timeout must be finite and greater than 0, got {timeout!r}")
    if timeout > MAX_TIMEOUT_SECONDS:
        raise _invalid(
            f"timeout must not exceed {MAX_TIMEOUT_SECONDS:g} seconds, got {timeout!r}",
            hint="Timeout is in seconds; use 1.5 for 1500 ms.",
        )
    return timeout


class SuiteRunner:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def _binary(self) -> tuple[str, str]:
        binary = resolve_godot_binary(self._settings.godot_bin)
        version = await detect_godot_version(binary, timeout=self._settings.request_timeout)
        return binary, version.display

    def _prepare_runner(self, root: Path) -> None:
        for source, target in (
            (_SUITE_SOURCE, root / _SUITE_TARGET),
            (_RUNNER_SOURCE, root / _RUNNER_TARGET),
        ):
            if not source.is_file():
                raise GdmcpError(
                    ErrorCode.GODOT_ERROR,
                    f"Test runner script not found: {source}",
                    hint="Reinstall gdmcp.",
                )
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8", newline="")
            except OSError as exc:
                raise GdmcpError(
                    ErrorCode.GODOT_ERROR,
                    f"Failed to prepare test runner: {exc}",
                    hint="Check project directory permissions.",
                ) from exc

    @staticmethod
    def _parse_result(stdout: str) -> JsonObject | None:
        for line in reversed(stdout.splitlines()):
            if not line.startswith(_RESULT_MARKER):
                continue
            try:
                decoded = json.loads(line[len(_RESULT_MARKER) :])
            except json.JSONDecodeError:
                return None
            if isinstance(decoded, dict):
                return cast(JsonObject, decoded)
            return None
        return None

    async def run_tests(
        self,
        project_path: str | None = None,
        *,
        path: str = "tests",
        filter: str | None = None,
        timeout: float | None = None,
    ) -> JsonObject:
        root = require_project_root(resolve_root(self._settings, project_path))
        if not isinstance(path, str) or not path or "\x00" in path:
            raise _invalid("path must be a non-empty string without NUL characters")
        resolved = resolve_project_path(
            root,
            path,
            must_exist=True,
            expect="dir",
            allow_root=True,
            deny_godot_dir=True,
        )
        if filter is not None:
            if not isinstance(filter, str) or "\x00" in filter:
                raise _invalid("filter must be a string without NUL characters or null")
            if not filter:
                filter = None
        run_timeout = _validate_timeout(timeout, self._settings.request_timeout)
        binary, version = await self._binary()
        self._prepare_runner(root)
        res_path = to_res_path(root, resolved)
        command = [
            binary,
            "--headless",
            "--path",
            str(root),
            "--script",
            "res://.godot/gdmcp/test_runner.gd",
            "--",
            "--root",
            res_path,
        ]
        if filter is not None:
            command.extend(["--filter", filter])
        result = await run_command(
            command,
            timeout=run_timeout,
            cwd=root,
            max_output_bytes=self._settings.max_output_bytes,
            max_output_lines=self._settings.max_output_lines,
            grace=self._settings.kill_grace,
        )
        parsed = self._parse_result(result.stdout)
        if parsed is None:
            return cast(
                JsonObject,
                {
                    "ok": False,
                    "returncode": result.returncode,
                    "path": res_path,
                    "filter": filter,
                    "total": 0,
                    "passed": 0,
                    "failed": 0,
                    "suites": [],
                    "tests": [],
                    "error": "Test runner did not emit GDMCP_TEST_RESULT marker",
                    "stdout": result.stdout,
                    "stderr": result.stderr,
                    "godot_version": version,
                },
            )
        raw_suites = parsed.get("suites", [])
        suites: list[JsonObject] = []
        tests: list[JsonObject] = []
        passed = 0
        failed = 0
        if isinstance(raw_suites, list):
            for raw_suite in raw_suites:
                if not isinstance(raw_suite, dict):
                    continue
                suite: JsonObject = raw_suite
                suites.append(suite)
                suite_path = suite.get("path")
                raw_tests = suite.get("tests", [])
                if not isinstance(raw_tests, list):
                    continue
                for raw_test in raw_tests:
                    if not isinstance(raw_test, dict):
                        continue
                    test: JsonObject = dict(raw_test)
                    test["suite"] = suite_path if isinstance(suite_path, str) else ""
                    status = test.get("status")
                    if status == "passed":
                        passed += 1
                    else:
                        failed += 1
                    tests.append(test)
        total = passed + failed
        ok = result.returncode == 0 and failed == 0
        return cast(
            JsonObject,
            {
                "ok": ok,
                "returncode": result.returncode,
                "path": res_path,
                "filter": filter,
                "total": total,
                "passed": passed,
                "failed": failed,
                "suites": suites,
                "tests": tests,
                "error": None,
                "stdout": result.stdout,
                "stderr": result.stderr,
                "godot_version": version,
            },
        )
