import math
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .errors import ErrorCode, GdmcpError
from .paths import resolve_project_root

DEFAULT_REQUEST_TIMEOUT = 30.0
MAX_TIMEOUT_SECONDS = 300.0
DEFAULT_KILL_GRACE = 2.0
DEFAULT_MAX_OUTPUT_BYTES = 64 * 1024
DEFAULT_MAX_OUTPUT_LINES = 2000
MIN_OUTPUT_BYTES = 4

_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})


def _config_error(message: str, hint: str | None = None) -> GdmcpError:
    return GdmcpError(ErrorCode.INVALID_CONFIG, message, hint=hint)


def _parse_float(
    env: Mapping[str, str],
    name: str,
    default: float,
    *,
    minimum: float,
    exclusive: bool,
) -> float:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise _config_error(
            f"{name} must be a number, got {raw!r}",
            hint="Use a finite number.",
        ) from exc
    if not math.isfinite(value) or (value <= minimum if exclusive else value < minimum):
        comparison = "greater than" if exclusive else "at least"
        raise _config_error(
            f"{name} must be finite and {comparison} {minimum}, got {raw!r}",
            hint=f"Set {name} to a valid number.",
        )
    return value


def _parse_int(
    env: Mapping[str, str],
    name: str,
    default: int,
    *,
    minimum: int,
) -> int:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise _config_error(
            f"{name} must be an integer, got {raw!r}",
            hint="Use a whole number.",
        ) from exc
    if value < minimum:
        raise _config_error(
            f"{name} must be at least {minimum}, got {raw!r}",
            hint=f"Set {name} to a value of at least {minimum}.",
        )
    return value


def _parse_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise _config_error(
        f"{name} must be a boolean, got {raw!r}",
        hint="Use true/false, yes/no, on/off, or 1/0.",
    )


def _detect_project_root() -> Path | None:
    current = Path.cwd().resolve()
    for candidate in (current, *current.parents):
        if (candidate / "project.godot").is_file():
            return candidate
    return None


@dataclass(frozen=True, slots=True)
class Settings:
    project_path: Path | None = None
    godot_bin: str | None = None
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT
    kill_grace: float = DEFAULT_KILL_GRACE
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    max_output_lines: int = DEFAULT_MAX_OUTPUT_LINES
    debug: bool = False

    def __post_init__(self) -> None:
        if not math.isfinite(self.request_timeout) or self.request_timeout <= 0:
            raise _config_error(
                f"request_timeout must be finite and greater than 0, got {self.request_timeout!r}"
            )
        if not math.isfinite(self.kill_grace) or self.kill_grace < 0:
            raise _config_error(
                f"kill_grace must be finite and at least 0, got {self.kill_grace!r}"
            )
        if self.max_output_bytes < MIN_OUTPUT_BYTES:
            raise _config_error(
                f"max_output_bytes must be at least {MIN_OUTPUT_BYTES}, got {self.max_output_bytes}"
            )
        if self.max_output_lines < 1:
            raise _config_error(
                f"max_output_lines must be at least 1, got {self.max_output_lines}"
            )
        if self.godot_bin is not None:
            stripped = self.godot_bin.strip()
            if not stripped:
                raise _config_error("godot_bin must not be blank")
            object.__setattr__(self, "godot_bin", stripped)
        if self.project_path is not None:
            object.__setattr__(self, "project_path", resolve_project_root(self.project_path))

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        source = os.environ if env is None else env

        project_raw = source.get("GDMCP_PROJECT", "").strip()
        project_path = (
            Path(project_raw).expanduser() if project_raw else _detect_project_root()
        )

        godot_raw = source.get("GODOT_BIN", "").strip()
        godot_bin = godot_raw or None

        return cls(
            project_path=project_path,
            godot_bin=godot_bin,
            request_timeout=_parse_float(
                source,
                "GDMCP_REQUEST_TIMEOUT",
                DEFAULT_REQUEST_TIMEOUT,
                minimum=0,
                exclusive=True,
            ),
            kill_grace=_parse_float(
                source,
                "GDMCP_KILL_GRACE",
                DEFAULT_KILL_GRACE,
                minimum=0,
                exclusive=False,
            ),
            max_output_bytes=_parse_int(
                source,
                "GDMCP_MAX_OUTPUT_BYTES",
                DEFAULT_MAX_OUTPUT_BYTES,
                minimum=MIN_OUTPUT_BYTES,
            ),
            max_output_lines=_parse_int(
                source,
                "GDMCP_MAX_OUTPUT_LINES",
                DEFAULT_MAX_OUTPUT_LINES,
                minimum=1,
            ),
            debug=_parse_bool(source, "GDMCP_DEBUG", False),
        )
