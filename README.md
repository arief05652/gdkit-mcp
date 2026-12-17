# gdmcp

MCP server for Godot 4 GDScript projects. Python 3.12-3.15 (tested), managed with uv.

## Scope

- Godot 4.3+ editor binary, headless daemon per project.
- GDScript only. C#, GDExtension, C++, and Rust are out of scope.
- Static typing with mypy strict for Python and typed GDScript for the daemon.
- `requires-python = ">=3.12"`: newer Python versions are allowed but only 3.12-3.15 are tested.
- Linux, macOS, and Windows. Process groups use POSIX signals on Unix and Job Objects (with a `taskkill` fallback) on Windows.

## Configuration

Environment variables:

- `GDMCP_PROJECT`: default Godot project directory.
- `GODOT_BIN`: Godot editor binary name or path.
- `GDMCP_REQUEST_TIMEOUT`: per-request timeout in seconds (default 30).
- `GDMCP_KILL_GRACE`: seconds to wait between signals when stopping processes (default 2).
- `GDMCP_MAX_OUTPUT_BYTES`: output buffer byte cap (default 65536, minimum 4).
- `GDMCP_MAX_OUTPUT_LINES`: output buffer line cap (default 2000, minimum 1).
- `GDMCP_DEBUG`: `true`/`false` internal debug logging (default false).

See [godot-mcp-audit.md](godot-mcp-audit.md) for the problems this project replaces and [PROGRESS.md](PROGRESS.md) for the current plan and status.

## Setup

```bash
uv sync
uv run ruff check .
uv run mypy
uv run pytest
```

Godot is not a Python dependency. Put the editor binary on `PATH` or set `GODOT_BIN`.

## CI

GitHub Actions runs ruff, mypy, and pytest on Linux, macOS, and Windows for Python 3.12-3.15. Linux jobs also run mypy with the Windows and macOS targets. See `.github/workflows/ci.yml`.
