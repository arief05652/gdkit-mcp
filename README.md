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
- `GDMCP_DEBUG`: `true`/`false` internal debug logging to stderr (default false).

See [godot-mcp-audit.md](godot-mcp-audit.md) for the problems this project replaces and [PROGRESS.md](PROGRESS.md) for the current plan and status.

## MCP client configuration

Run the server over stdio from a checkout:

```bash
GDMCP_PROJECT=/path/to/godot-project GODOT_BIN=/path/to/godot uv run --directory /path/to/gdmcp gdmcp
```

Or install the console script once:

```bash
uv tool install /path/to/gdmcp
```

Then point an MCP client at the server. Example for clients that use an `mcpServers` JSON block (Claude Desktop, Cursor, and similar):

```json
{
  "mcpServers": {
    "godot": {
      "command": "uv",
      "args": [
        "run",
        "--locked",
        "--directory",
        "/path/to/gdmcp",
        "gdmcp"
      ],
      "env": {
        "GDMCP_PROJECT": "/path/to/godot-project",
        "GODOT_BIN": "/path/to/godot"
      }
    }
  }
}
```

If you installed with `uv tool install`, use `"command": "gdmcp"` and `"args": []` instead. `GDMCP_PROJECT` is optional when every tool call passes `project_path`; `GODOT_BIN` is optional when Godot is on `PATH`.

## Tools

Status, projects, processes, and files:

- `godot_status`, `get_godot_version`: Godot binary/version, daemon status, and tracked process status.
- `list_projects`, `get_project_info`: bounded project discovery and cached project metadata/structure.
- `launch_editor`, `run_project`, `run_scene`, `stop_project`: tracked editor/game processes with output buffers. `run_project` and `run_scene` accept `scene`, `quit_after`, and user `args`.
- `run_script`: run a GDScript file once in headless Godot with user args and return stdout/stderr.
- `get_debug_output`, `wait_for_output`: bounded incremental output with cursor and pattern wait.
- `read_file`, `write_file`, `edit_file`: project-contained atomic text file operations.
- `search_project`, `list_resources`: bounded text search and Godot resource listing.
- `run_headless_check`: GDScript parse check for one file or the whole project via Godot exit codes.
- `get_uid`, `update_project_uids`: Godot 4.4+ resource UIDs; update defaults to dry-run.

Scene and resource tools:

- `get_scene_tree`: inspect the working-copy tree, node paths, scripts, and properties.
- `create_scene`, `open_scene`, `reload_scene`: manage the active working copy.
- `add_node`: add a batch of nodes with typed properties.
- `set_node_property`, `remove_node`, `attach_script`: edit the working copy.
- `create_resource`, `edit_resource`: create and edit `.tres`/`.res`/`.theme`/`.material` resources with typed properties.
- `save_scene`, `save_scene_as`: persist the working copy to disk.

Typed values cover vectors, `Rect2`, `Transform2D`/`Transform3D`, `Basis`, `Quaternion`, `Plane`, `AABB`, `Projection`, `Color`, `NodePath`, `StringName`, `Array` (with `element_type`), `Dictionary`, `Packed*Array`, and `Resource` paths or inline resources (`resource_type` + `properties`). Resource assignment accepts scenes, scripts, images, audio, fonts, shaders, and resource files.

Scene edits stay in the daemon working copy until saved. `create_scene` writes the initial scene file immediately. Each project gets one headless Godot daemon over authenticated localhost JSON-lines TCP; a project lock prevents two daemons from owning the same project. The daemon accepts multiple connections, clients reconnect without restarting it, and every mutation is mirrored to `.godot/gdmcp/recovery.scn` so a crash restart restores unsaved edits. A clean shutdown removes the recovery files.

File tools reject paths outside the project, `.godot` paths, and `.cs` files. `list_projects` defaults to the current working directory and skips hidden/heavy directories; pass `root_path` to scan elsewhere. `run_headless_check` uses `--headless --check-only --script` and checks exit codes, not stderr text. `update_project_uids` assigns valid Godot UIDs in Python, inserts `uid=` into text `.tscn`/`.tres` headers, then runs `--import` to create script/shader `.uid` sidecars and refresh the cache.

## MCP behavior

- Every tool declares `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` annotations.
- Results include explicit `outputSchema` definitions and `structuredContent` alongside the text content.
- Long operations (`run_headless_check`, `update_project_uids`, `wait_for_output`) emit MCP progress notifications when the client supplies a progress token.
- The server reports its version from the installed package metadata.
- `SIGINT`, `SIGTERM`, and `SIGHUP` trigger graceful cleanup: tracked editor/game processes are stopped with escalation and Godot daemons are shut down cleanly before exit.

## Setup

```bash
uv sync
uv run ruff check .
uv run mypy
uv run pytest
```

Godot is not a Python dependency. Put the editor binary on `PATH` or set `GODOT_BIN`.

Integration tests use `GODOT_BIN` when available and skip otherwise:

```bash
GODOT_BIN=/path/to/godot uv run pytest -q tests/test_daemon_integration.py
```

## CI

GitHub Actions runs ruff, mypy, and pytest on Linux, macOS, and Windows for Python 3.12-3.15. Linux jobs also run mypy with the Windows and macOS targets. A separate integration job installs Godot 4.3 and 4.8 on Linux, macOS, and Windows and runs the daemon, process, headless-check, and UID integration tests. See `.github/workflows/ci.yml`.

## Known limits

- `update_project_uids` covers scripts, shaders, and text `.tscn`/`.tres` files. Godot does not store UIDs in binary `.scn`/`.res` files during `--import`, so those are not auto-assigned.
- Windows and macOS runtime behavior is covered by CI after the repository is pushed; local verification here runs Linux.
