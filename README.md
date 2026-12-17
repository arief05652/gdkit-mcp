# gdmcp

MCP server for Godot 4 GDScript projects. Python 3.12, managed with uv.

## Scope

- Godot 4.3+ editor binary, headless daemon per project.
- GDScript only. C#, GDExtension, C++, and Rust are out of scope.
- Static typing with mypy strict for Python and typed GDScript for the daemon.

See [godot-mcp-audit.md](godot-mcp-audit.md) for the problems this project replaces and [PROGRESS.md](PROGRESS.md) for the current plan and status.

## Setup

```bash
uv sync
uv run ruff check .
uv run mypy
uv run pytest
```

Godot is not a Python dependency. Put the editor binary on `PATH` or set `GODOT_BIN`.
