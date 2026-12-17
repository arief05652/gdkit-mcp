# gdmcp

`gd-mcp` is an MCP server for Godot 4 GDScript projects. The Python package is named `gd-mcp`, and the installed console command is `gdmcp`. Python 3.12-3.15 (tested), managed with uv.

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

See [PROGRESS.md](PROGRESS.md) for the current plan and status.

## Installation

### From PyPI

```bash
uv tool install gd-mcp
# or
pip install gd-mcp
```

This installs the `gdmcp` console command. Make sure the tool bin directory (for example `~/.local/bin`) is on `PATH`.

### From source

```bash
git clone https://github.com/arief05652/gd-mcp.git
cd gd-mcp
uv sync
uv build
uv tool install dist/gd_mcp-0.1.0-py3-none-any.whl
```

You can also install the checkout directly without building first:

```bash
uv tool install .
```

Or run it without installing it globally:

```bash
uv run --locked --directory /path/to/gd-mcp gdmcp
```

## How it works

```mermaid
flowchart TD
    Client["MCP client<br/>(Claude Desktop, Cursor, etc.)"]
    Server["gdmcp server<br/>(Python, FastMCP)"]

    Client -->|"MCP over stdio (JSON-RPC)"| Server
    Server -->|"results / progress"| Client

    SceneTools["Scene / resource / project settings tools"]
    FileTools["File / search / input-map / autoload tools"]
    ProcessTools["run_project / run_scene<br/>launch_editor / stop_project"]
    HeadlessTools["run_script / run_headless_check<br/>update_project_uids"]

    Server --> SceneTools
    Server --> FileTools
    Server --> ProcessTools
    Server --> HeadlessTools

    Daemon["Persistent headless Godot daemon<br/>per project"]
    WorkingCopy["In-memory working copy<br/>authenticated localhost TCP (JSON-lines)"]
    Lock[".godot/gdmcp.lock<br/>one daemon per project"]
    Recovery[".godot/gdmcp/recovery.scn<br/>+ recovery.json"]
    ProjectFiles[("Project files")]

    SceneTools -->|"scene edits and queries"| Daemon
    Daemon --> WorkingCopy
    Daemon --> Lock
    Daemon --> Recovery
    Daemon -->|"save_scene / save_scene_as"| ProjectFiles

    FileTools -->|"path guards, atomic writes"| ProjectFiles
    FileTools -.->|"invalidate .gd script cache"| Daemon

    GameProc["Tracked Godot game or editor process"]
    Bridge["game_bridge.gd<br/>run_project / run_scene"]

    ProcessTools --> GameProc
    GameProc --> Bridge
    Server -->|"send_input / take_screenshot"| Bridge
    Bridge -->|"input injection / viewport PNG"| Server
    ProcessTools -->|"bounded output buffers"| Output["get_debug_output<br/>wait_for_output"]

    HeadlessTools --> Headless["One-shot headless Godot processes"]
    Headless --> ProjectFiles
```

The MCP server speaks stdio to the client and keeps Godot state in a persistent headless daemon per project. Scene edits happen in the daemon working copy and reach disk only through `save_scene` or `save_scene_as`; `create_scene` writes the initial file immediately. Recovery files let a crashed daemon restore unsaved edits on restart.

## MCP client configuration

Example for clients that use an `mcpServers` JSON block (Claude Desktop, Cursor, and similar).

### Installed from PyPI or a built wheel

```json
{
  "mcpServers": {
    "godot": {
      "command": "gdmcp",
      "args": [],
      "env": {
        "GDMCP_PROJECT": "/path/to/godot-project",
        "GODOT_BIN": "/path/to/godot"
      }
    }
  }
}
```

### Run from a source checkout with uv

```json
{
  "mcpServers": {
    "godot": {
      "command": "uv",
      "args": [
        "run",
        "--locked",
        "--directory",
        "/path/to/gd-mcp",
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

### Run from PyPI without installing with uvx

```json
{
  "mcpServers": {
    "godot": {
      "command": "uvx",
      "args": ["--from", "gd-mcp", "gdmcp"],
      "env": {
        "GDMCP_PROJECT": "/path/to/godot-project",
        "GODOT_BIN": "/path/to/godot"
      }
    }
  }
}
```

Notes:

- `GDMCP_PROJECT` is optional when every tool call passes `project_path`.
- `GODOT_BIN` is optional when the Godot editor binary is on `PATH`.
- Typical `GODOT_BIN` values: `/usr/local/bin/godot` or `/path/to/Godot_v4.8-stable_linux.x86_64` on Linux, `/Applications/Godot.app/Contents/MacOS/Godot` on macOS, and `C:/Tools/Godot_v4.8-stable_win64.exe` on Windows.
- On Windows, use forward slashes in JSON paths or escape backslashes (`C:\\Tools\\...`).

## Tools

Status, projects, processes, and files:

- `godot_status`, `get_godot_version`: Godot binary/version, daemon status, and tracked process status.
- `list_projects`, `get_project_info`: bounded project discovery and cached project metadata/structure.
- `launch_editor`, `run_project`, `run_scene`, `stop_project`: tracked editor/game processes with output buffers. `run_project` and `run_scene` accept `scene`, `quit_after`, and user `args`.
- `send_input`: inject action, key, mouse motion, or mouse button events into the running game.
- `take_screenshot`: capture the running game viewport to a PNG inside the project.
- `run_script`: run a GDScript file once in headless Godot with user args and return stdout/stderr.
- `get_debug_output`, `wait_for_output`: bounded incremental output with cursor and pattern wait.
- `read_file`, `write_file`, `edit_file`, `delete_file`, `move_file`: project-contained atomic text file operations, deletion, and move/rename.
- `search_project`, `list_resources`: bounded text search and Godot resource listing.
- `get_project_setting`, `set_project_setting`: read and write `project.godot` settings through Godot `ProjectSettings`.
- `get_input_action`, `set_input_action`, `remove_input_action`: manage input map actions and bindings (`key`, `mouse_button`, `joypad_button`, `joypad_motion`).
- `set_autoload`, `remove_autoload`, `list_autoloads`: manage GDScript autoload entries.
- `run_headless_check`: GDScript parse check for one file or the whole project via Godot exit codes and parse-error output.
- `get_uid`, `update_project_uids`: Godot 4.4+ resource UIDs; update defaults to dry-run.

Scene and resource tools:

- `get_scene_tree`: inspect the working-copy tree, node paths, scripts, groups, and properties. Filter with `node_path`, `properties`, or `include_properties=false` to save tokens.
- `create_scene`, `open_scene`, `reload_scene`, `delete_scene`: manage the active working copy.
- `add_node`: add a batch of nodes with typed properties.
- `set_node_property`, `set_node_properties`, `remove_node`, `attach_script`: edit the working copy. `set_node_properties` applies a batch atomically and rolls back on error.
- `rename_node`, `duplicate_node`, `reparent_node`: rename, duplicate (with children), and move nodes.
- `add_node_group`, `remove_node_group`, `connect_signal`, `disconnect_signal`: manage persistent groups and signal connections.
- `create_resource`, `edit_resource`: create and edit `.tres`/`.res`/`.theme`/`.material` resources with typed properties.
- `save_scene`, `save_scene_as`: persist the working copy to disk. `save_scene` refuses to overwrite a scene file changed on disk since it was loaded/saved unless `overwrite=true`.

Typed values cover vectors, `Rect2`, `Transform2D`/`Transform3D`, `Basis`, `Quaternion`, `Plane`, `AABB`, `Projection`, `Color`, `NodePath`, `StringName`, `Array` (with `element_type`), `Dictionary`, `Packed*Array`, and `Resource` paths or inline resources (`resource_type` + `properties`). Resource assignment accepts scenes, scripts, images, audio, fonts, shaders, and resource files.

Scene edits stay in the daemon working copy until saved. `create_scene` writes the initial scene file immediately. Each project gets one headless Godot daemon over authenticated localhost JSON-lines TCP; a project lock prevents two daemons from owning the same project. The daemon accepts multiple connections, clients reconnect without restarting it, and every mutation is mirrored to `.godot/gdmcp/recovery.scn` so a crash restart restores unsaved edits. A clean shutdown removes the recovery files.

`run_project` and `run_scene` launch the game through a small generated bridge script at `.godot/gdmcp/game_bridge.gd` so `send_input` and `take_screenshot` can talk to it over authenticated localhost TCP. `send_input` accepts `action` (`action`, `pressed`, optional `strength`), `key` (`key`, `pressed`), `mouse_motion` (`position`, optional `relative`), and `mouse_button` (`position`, `button`, `pressed`, optional `double_click`). `take_screenshot` writes a PNG to the optional project path or to `.godot/gdmcp/screenshots/`; it requires a non-headless game window with a display.
File tools reject paths outside the project, `.godot` paths, and `.cs` files. `write_file`, `edit_file`, `move_file`, and `delete_file` invalidate the daemon's GDScript cache when a daemon is running. `list_projects` defaults to the current working directory and skips hidden/heavy directories; pass `root_path` to scan elsewhere. `run_headless_check` uses `--headless --check-only --script` and treats nonzero exit codes or Godot parse-error markers as failures (some Godot macOS builds exit 0 on parse errors). `update_project_uids` assigns valid Godot UIDs in Python, inserts `uid=` into text `.tscn`/`.tres` headers, then runs `--import` to create script/shader `.uid` sidecars and refresh the cache.

## MCP behavior

- Every tool declares `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` annotations.
- Results include explicit `outputSchema` definitions and `structuredContent` alongside the text content.
- Long operations (`run_headless_check`, `update_project_uids`, `wait_for_output`) emit MCP progress notifications when the client supplies a progress token.
- The server reports its version from the installed package metadata.
- `SIGINT`, `SIGTERM`, and `SIGHUP` trigger graceful cleanup: tracked editor/game processes are stopped with escalation and Godot daemons are shut down cleanly before exit.

## Development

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
- `take_screenshot` requires a non-headless game window; headless games return a clear error. Windowed screenshot integration tests skip on CI without a display.
- `save_scene` detects scene files changed on disk since load/save by content hash. Unsaved in-memory edits inside an open Godot editor window cannot be detected from outside the editor, so save the editor scene or close the editor before saving from the daemon.
- Windows and macOS runtime behavior is covered by CI after the repository is pushed; local verification here runs Linux.
