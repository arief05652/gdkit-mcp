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
uv tool install dist/gdkit_mcp-0.1.2-py3-none-any.whl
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

## MCP behavior

- Every tool declares `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` annotations.
- Results include explicit `outputSchema` definitions and `structuredContent` alongside the text content.
- Long operations (`run_headless_check`, `update_project_uids`, `wait_for_output`) emit MCP progress notifications when the client supplies a progress token.
- Server instructions tell agents to verify gameplay/UI changes with automated checks (`run_scene`, `send_input`, `take_screenshot`, `stop_project`) instead of asking the user to play manually. Agents are told to announce non-headless game windows before opening them.
- Tool `timeout` arguments are in seconds (not milliseconds) and are capped at 300 seconds. Oversized values fail fast with a hint to use `1.5` for `1500 ms`.
- `set_node_property`, `set_node_properties`, `add_node`, and `set_project_setting` accept plain JSON for common Godot types based on the target type: `Vector2`/`Vector3` arrays or `{x,y}`, `Color` arrays, `{r,g,b,a}`, or `#rrggbb`, and `Rect2` arrays. Typed wrappers such as `{"type":"Vector2","value":[x,y]}` remain supported.
- `send_input` events are documented in the tool schema: `action`, `key`, `mouse_motion`, and `mouse_button`. Pressed keys/actions stay held until a matching `pressed:false` event.
- `run_script` defaults to headless with the Dummy audio driver. Pass `headless:false` (and optionally `audio_driver`) for live audio/display checks.
- Runtime tools inspect the running game through the bridge: `get_game_tree`, `get_node_info`, `get_ui_elements`, `get_game_state`, `eval_game`, and `wait_for_condition`. `eval_game` evaluates read-only GDScript expressions against a node; assignments, IO, and mutating methods are rejected.
- `get_class_info` returns ClassDB property metadata and defaults; `get_resource` loads a resource through Godot and returns serialized properties.
- `instantiate_scene` adds another scene as a child instance; `create_inherited_scene` creates and opens a `.tscn` inherited from a base scene. Saving an inherited scene preserves the base instance and writes only property overrides and added nodes.
- `run_tests` discovers GDScript suites under `tests/` (or another project directory), supports `filter`, and returns per-test pass/fail results. Suites extend `res://.godot/gdmcp/test_suite.gd`, define `test_*` methods, and may define `setup`, `teardown`, `setup_suite`, and `teardown_suite`. The suite helper provides `assert_true`, `assert_false`, `assert_eq`, `assert_ne`, `assert_null`, `assert_not_null`, `assert_contains`, `assert_gt`, and `assert_lt`.
- `import_project` runs headless `--import`. `export_project` validates a preset in `export_presets.cfg` and runs `--export-release` or `--export-debug` to a path inside the project.
- `delete_file` on a `.tscn`/`.scn` file that is the active daemon scene closes the working copy automatically; `delete_scene` still provides dirty-scene confirmation.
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

## What's new in 0.1.2

- Tool `timeout` arguments are documented as seconds and capped at 300 seconds.
- Server instructions tell agents to verify gameplay/UI with automation and announce non-headless game windows.
- Plain JSON values are accepted for common Godot types in node properties and project settings, with clearer type errors.
- `send_input` and `add_node` schemas include concrete examples.
- `run_script` supports `headless:false` and `audio_driver` for live audio checks.
- `project.godot` is auto-detected from the server working directory when `GDMCP_PROJECT` is unset.
- `delete_file` closes an active daemon scene working copy, and `get_scene_tree` includes explicitly filtered non-storage properties such as `size`.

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
