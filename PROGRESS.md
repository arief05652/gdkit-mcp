# Progress

Status: Fase 1 selesai, CI matrix ditambahkan, lanjut Fase 2 (daemon dan tool scene).

Legenda: `[x]` selesai, `[ ]` belum, `[~]` dikerjakan.

## Keputusan

- Python 3.12-3.15 (tested), uv, `mcp` Python SDK (`FastMCP` dari `mcp.server.fastmcp`), Pydantic v2. `requires-python = ">=3.12"` tanpa batas atas.
- Godot 4.3+ editor binary. Godot 3.x dan versi di bawah 4.3 ditolak.
- GDScript only. Tidak ada dukungan C#, GDExtension, C++, atau Rust.
- Daemon Godot persisten per project lewat TCP localhost dengan token.
- Working copy scene di memori daemon. `save_scene` menulis ke disk.
- Path user wajib relatif dan harus resolve di dalam root project. Separator `\` dinormalisasi ke `/`.
- Python memakai `mypy --strict`; daemon GDScript memakai typed GDScript.
- Cross-platform: POSIX process group (Linux/macOS) dan Windows Job Object dengan fallback `taskkill`.
- Debug off default. Output game dibatasi dengan ring buffer dan cursor.

## Fase 0: Setup

- [x] `pyproject.toml`, `.python-version`, `.gitignore`
- [x] Package `src/gdmcp` dan marker `py.typed`
- [x] `README.md` dan `PROGRESS.md`
- [x] `uv sync` dan verifikasi import
- [x] Inisialisasi git dan commit awal

## Fase 1: Fondasi

- [x] Config server dan validasi env (`src/gdmcp/config.py`)
- [x] Error terstruktur (`code`, `message`, `hint`) (`src/gdmcp/errors.py`)
- [x] Validasi path dan containment check (`src/gdmcp/paths.py`)
- [x] Typed property parser (`src/gdmcp/properties.py`)
- [x] Process manager dengan timeout dan kill escalation (`src/gdmcp/process.py`)
- [x] Output ring buffer dengan cursor (`src/gdmcp/output.py`)
- [x] Unit test fondasi (88 test)

## Fase 2: Daemon dan tool scene

- [ ] Protokol JSON-lines TCP dan handshake daemon
- [ ] `daemon.gd`: lifecycle, auth, scene working copy
- [ ] Crash detection, restart, dan lock per project
- [ ] `get_scene_tree`, `create_scene`, `open_scene`, `reload_scene`
- [ ] `add_node` batch dengan typed properties
- [ ] `set_node_property`, `remove_node`, `attach_script`
- [ ] `save_scene`, `save_scene_as`
- [ ] Integration test daemon (skip jika Godot tidak ada)

## Fase 3: Project, proses, dan file

- [ ] `godot_status`, `get_godot_version` (cache versi)
- [ ] `list_projects`, `get_project_info` (bounded dan cached)
- [ ] `launch_editor`, `run_project`, `stop_project`
- [ ] `get_debug_output`, `wait_for_output`
- [ ] `read_file`, `write_file`, `edit_file`
- [ ] `search_project`, `list_resources`
- [ ] `run_headless_check` (GDScript)
- [ ] `get_uid`, `update_project_uids` (4.4+, dry-run default)

## Fase 4: Kualitas MCP dan rilis

- [ ] Tool annotations, `outputSchema`, `structuredContent`
- [ ] Progress notification untuk operasi panjang
- [ ] Cleanup SIGINT, SIGTERM, SIGHUP
- [x] CI: ruff, mypy, pytest di Python 3.12-3.15 dan OS Linux/macOS/Windows (workflow siap, menunggu run GitHub pertama)
- [ ] Dokumentasi penggunaan dan konfigurasi MCP client

## Di luar scope

- Screenshot viewport
- `resave_resources`
- Fallback one-shot untuk operasi scene
- C#, GDExtension, C++, Rust
- Godot 3.x dan Godot <4.3
