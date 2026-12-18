# gdkit-mcp

`gdkit-mcp` is an MCP server for Godot 4 GDScript projects. The Python package is named `gdkit-mcp`, and the installed console command is `gdmcp`. Python 3.12-3.15 (tested), managed with uv.

## Scope

- Godot 4.3+ editor binary, headless daemon per project.
- GDScript only. C#, GDExtension, C++, and Rust are out of scope.
- Static typing with mypy strict for Python and typed GDScript for the daemon.
- `requires-python = ">=3.12"`: newer Python versions are allowed but only 3.12-3.15 are tested.
- Linux, macOS, and Windows. Process groups use POSIX signals on Unix and Job Objects (with a `taskkill` fallback) on Windows.

## Configuration

Environment variables:

- `GDMCP_PROJECT`: default Godot project directory. If unset, the server searches the current working directory and its parents for `project.godot`.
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
uv tool install gdkit-mcp
# or
pip install gdkit-mcp
```

This installs the `gdmcp` console command. Find the exact binary directory with:

```bash
uv tool dir --bin
```

By default this is `~/.local/bin` on Linux/macOS and `%USERPROFILE%\.local\bin` on Windows. Make sure that directory is on `PATH`, or use the absolute binary path in the MCP client configuration below.

### From source

```bash
git clone https://github.com/arief05652/gd-mcp.git gdkit-mcp
cd gdkit-mcp
uv sync
uv build
uv tool install dist/gdkit_mcp-0.2.0-py3-none-any.whl
```

You can also install the checkout directly without building first:

```bash
uv tool install .
```

Or run it without installing it globally:

```bash
uv run --locked --directory /path/to/gdkit-mcp gdmcp
```

## How it works

```mermaid
flowchart TD
    Client["MCP client<br/>(Claude Desktop, Cursor, etc.)"]
    Server["gdkit-mcp server<br/>(Python, FastMCP)"]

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

### Installed with `uv tool` (PyPI, wheel, or source)

MCP clients often start the server without loading your shell `PATH`, so use the absolute path to the installed `gdmcp` binary from `uv tool dir --bin`:

```json
{
  "mcpServers": {
    "godot": {
      "command": "/home/you/.local/bin/gdmcp",
      "args": [],
      "env": {
        "GDMCP_PROJECT": "/path/to/godot-project",
        "GODOT_BIN": "/path/to/godot"
      }
    }
  }
}
```

Replace `/home/you/.local/bin/gdmcp` with the output of `uv tool dir --bin` plus `/gdmcp`. On Windows, use the `.exe` path, for example `"command": "C:/Users/you/.local/bin/gdmcp.exe"`. If `gdmcp` is already on the MCP client's `PATH`, `"command": "gdmcp"` also works.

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
        "/path/to/gdkit-mcp",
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
      "args": ["--from", "gdkit-mcp", "gdmcp"],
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
- For `uv tool install`, always prefer the absolute `gdmcp` binary path from `uv tool dir --bin` unless the MCP client is known to inherit your shell `PATH`.

## Available tools

- **Project and process:** `godot_status`, `get_godot_version`, `list_projects`, `get_project_info`, `launch_editor`, `run_project`, `run_scene`, `run_script`, `run_headless_check`, `run_tests`, `stop_project`, `get_debug_output`, `wait_for_output`, `import_project`, `export_project`, `scaffold_project`
- **Runtime game:** `get_game_tree`, `get_node_info`, `get_ui_elements`, `get_game_state`, `eval_game`, `wait_for_condition`, `send_input`, `take_screenshot`
- **Files:** `read_file`, `write_file`, `edit_file`, `delete_file`, `move_file`, `search_project`, `list_resources`, `check_script`
- **Project settings:** `get_project_setting`, `set_project_setting`, `get_input_action`, `set_input_action`, `remove_input_action`, `set_autoload`, `remove_autoload`, `list_autoloads`
- **Scene and resources:** `get_scene_tree`, `get_class_info`, `get_resource`, `instantiate_scene`, `create_inherited_scene`, `create_scene`, `open_scene`, `reload_scene`, `add_node`, `set_node_property`, `set_node_properties`, `remove_node`, `rename_node`, `duplicate_node`, `reparent_node`, `attach_script`, `add_node_group`, `remove_node_group`, `connect_signal`, `disconnect_signal`, `create_resource`, `edit_resource`, `save_scene`, `save_scene_as`, `delete_scene`, `batch_edit`, `undo_last_batch`
- **Domain helpers:** `create_material`, `create_shader`, `create_animation`, `list_audio_buses`, `set_audio_bus`, `create_theme`, `edit_theme`
- **UID:** `get_uid`, `update_project_uids`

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

## What's new in 0.2.0

- Runtime game inspection through the bridge: `get_game_tree`, `get_node_info`, `get_ui_elements`, `get_game_state`, `eval_game`, and `wait_for_condition`.
- Structured GDScript test runner: `run_tests` with discovery, setup/teardown, filters, timeout, and per-test results.
- Class/resource introspection: `get_class_info` and `get_resource`.
- Scene instancing and inheritance: `instantiate_scene` and `create_inherited_scene` with inherited-scene save preservation.
- Project import/export: `import_project` and `export_project` with preset validation and release/debug modes.
- Structured script diagnostics: `check_script` plus automatic diagnostics on `.gd` writes/edits.
- Domain helpers: materials, shaders, animations, audio buses, and themes.
- Atomic multi-scene batch edits with rollback and `undo_last_batch`.
- Project scaffolding with `empty`, `2d`, and `3d` templates.
- README `Available tools` section lists all 76 MCP tools.

## Known limits

- `update_project_uids` covers scripts, shaders, and text `.tscn`/`.tres` files. Godot does not store UIDs in binary `.scn`/`.res` files during `--import`, so those are not auto-assigned.
- `take_screenshot` requires a non-headless game window; headless games return a clear error. Windowed screenshot integration tests skip on CI without a display.
- `save_scene` detects scene files changed on disk since load/save by content hash. Unsaved in-memory edits inside an open Godot editor window cannot be detected from outside the editor, so save the editor scene or close the editor before saving from the daemon.
- Windows and macOS runtime behavior is covered by CI after the repository is pushed; local verification here runs Linux.
- Headless Godot runs with the Dummy audio driver. `AudioStreamPlayback` instances are released asynchronously by the audio thread; stop players, free nodes, then await a short timer (for example `await create_timer(0.2).timeout`) before `quit(0)` to avoid `ObjectDB instances were leaked at exit` warnings.
- `eval_game` is a read-only expression guard, not a sandbox. It blocks assignments, IO, and common mutating methods, but project scripts and engine calls can still have side effects; use it for inspection.
- `run_tests` timeout covers the whole headless Godot process, not each individual test. A hanging test fails the run with a timeout error.
- `export_project` requires export templates installed for the target preset. Output paths must stay inside the project directory.
- Inherited scenes can preserve property overrides and added nodes; removing a node that exists in the base scene blocks save with a clear error.
- Script diagnostics use Godot `--check-only`; Godot reports the error line, so `column` defaults to 1 unless Godot provides a column.
- `undo_last_batch` keeps snapshots in memory for the current server session only. Restarting the server clears batch undo history.
- `scaffold_project` creates minimal `empty`, `2d`, or `3d` starter files and does not install export presets or run the editor.
