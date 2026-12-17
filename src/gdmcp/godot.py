import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from .errors import ErrorCode, GdmcpError
from .process import run_command

MIN_MAJOR = 4
MIN_MINOR = 3
_VERSION_RE = re.compile(r"(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?")

_version_cache: dict[str, "GodotVersion"] = {}


@dataclass(frozen=True, slots=True)
class GodotVersion:
    binary: str
    raw: str
    major: int
    minor: int
    patch: int | None

    @property
    def display(self) -> str:
        return f"{self.major}.{self.minor}" + (f".{self.patch}" if self.patch is not None else "")


def parse_godot_version(raw: str, *, binary: str = "godot") -> GodotVersion:
    text = raw.strip()
    match = _VERSION_RE.search(text)
    if match is None:
        raise GdmcpError(
            ErrorCode.UNSUPPORTED_VERSION,
            f"Could not parse Godot version: {text or '<empty>'}",
            hint="Set GODOT_BIN to a Godot 4.3+ editor binary.",
        )
    major = int(match.group("major"))
    minor = int(match.group("minor"))
    patch_text = match.group("patch")
    patch = int(patch_text) if patch_text is not None else None
    if major != MIN_MAJOR or minor < MIN_MINOR:
        raise GdmcpError(
            ErrorCode.UNSUPPORTED_VERSION,
            f"Godot 4.3+ is required, found {major}.{minor}",
            hint="Set GODOT_BIN to a Godot 4.3 or newer editor binary.",
        )
    return GodotVersion(binary=binary, raw=text, major=major, minor=minor, patch=patch)


def resolve_godot_binary(configured: str | None) -> str:
    if configured is not None and configured.strip():
        candidate = configured.strip()
        expanded = os.path.expanduser(candidate)
        if os.sep in expanded or (os.altsep is not None and os.altsep in expanded):
            path = Path(expanded)
            if path.is_file():
                return str(path.resolve())
            raise GdmcpError(
                ErrorCode.GODOT_ERROR,
                f"Godot binary not found: {candidate}",
                hint="Check GODOT_BIN or install Godot 4.3+.",
            )
        found = shutil.which(expanded)
        if found is not None:
            return found
        raise GdmcpError(
            ErrorCode.GODOT_ERROR,
            f"Godot binary not found on PATH: {candidate}",
            hint="Set GODOT_BIN to the Godot 4.3+ editor binary.",
        )
    for name in ("godot", "godot4"):
        found = shutil.which(name)
        if found is not None:
            return found
    raise GdmcpError(
        ErrorCode.GODOT_ERROR,
        "Godot binary not found",
        hint="Put Godot 4.3+ on PATH or set GODOT_BIN.",
    )


async def detect_godot_version(binary: str, *, timeout: float) -> GodotVersion:
    cached = _version_cache.get(binary)
    if cached is not None:
        return cached
    result = await run_command([binary, "--version"], timeout=timeout)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise GdmcpError(
            ErrorCode.GODOT_ERROR,
            f"Godot version check failed with exit code {result.returncode}: {detail}",
            hint="Set GODOT_BIN to a working Godot 4.3+ editor binary.",
        )
    version = parse_godot_version(result.stdout or result.stderr, binary=binary)
    _version_cache[binary] = version
    return version


def clear_version_cache() -> None:
    _version_cache.clear()
