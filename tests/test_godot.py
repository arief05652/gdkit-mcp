import os
from pathlib import Path

import pytest

from gdmcp.errors import ErrorCode, GdmcpError
from gdmcp.godot import (
    clear_version_cache,
    detect_godot_version,
    parse_godot_version,
    resolve_godot_binary,
)


@pytest.fixture(autouse=True)
def reset_cache() -> None:
    clear_version_cache()
    yield
    clear_version_cache()


def test_parse_godot_version() -> None:
    version = parse_godot_version("4.3.stable.official.77dcf97d8")
    assert (version.major, version.minor, version.patch) == (4, 3, None)
    assert version.display == "4.3"
    version = parse_godot_version("4.4.1.stable.official.abc")
    assert (version.major, version.minor, version.patch) == (4, 4, 1)
    assert version.display == "4.4.1"


@pytest.mark.parametrize("raw", ["3.5.3.stable.official", "4.2.stable", "not a version", ""])
def test_parse_rejects_old_or_invalid_versions(raw: str) -> None:
    with pytest.raises(GdmcpError) as exc:
        parse_godot_version(raw)
    assert exc.value.code is ErrorCode.UNSUPPORTED_VERSION


def test_resolve_configured_path(tmp_path: Path) -> None:
    binary = tmp_path / "godot"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    assert resolve_godot_binary(str(binary)) == str(binary.resolve())


def test_resolve_configured_name_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    suffix = ".exe" if os.name == "nt" else ""
    binary = tmp_path / f"godot-fake{suffix}"
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    resolved = resolve_godot_binary("godot-fake")
    assert Path(resolved).samefile(binary)


def test_resolve_missing_binary(tmp_path: Path) -> None:
    with pytest.raises(GdmcpError) as exc:
        resolve_godot_binary(str(tmp_path / "missing"))
    assert exc.value.code is ErrorCode.GODOT_ERROR
    with pytest.raises(GdmcpError) as exc:
        resolve_godot_binary("definitely-not-a-godot-binary")
    assert exc.value.code is ErrorCode.GODOT_ERROR


@pytest.mark.skipif(os.name != "posix", reason="POSIX shebang script")
async def test_detect_version_caches(tmp_path: Path) -> None:
    binary = tmp_path / "godot"
    binary.write_text("#!/bin/sh\necho '4.3.stable.official.abc'\n")
    binary.chmod(0o755)
    version = await detect_godot_version(str(binary), timeout=5)
    assert version.display == "4.3"
    binary.write_text("#!/bin/sh\necho 'broken'\n")
    cached = await detect_godot_version(str(binary), timeout=5)
    assert cached.display == "4.3"


@pytest.mark.skipif(os.name != "posix", reason="POSIX shebang script")
async def test_detect_rejects_old_version(tmp_path: Path) -> None:
    binary = tmp_path / "godot"
    binary.write_text("#!/bin/sh\necho '3.5.3.stable.official'\n")
    binary.chmod(0o755)
    with pytest.raises(GdmcpError) as exc:
        await detect_godot_version(str(binary), timeout=5)
    assert exc.value.code is ErrorCode.UNSUPPORTED_VERSION
