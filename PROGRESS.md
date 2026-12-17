# Progress

Status: Fase 0-4 selesai. Perbaikan bug Fase 1 feedback selesai; Fase 2 feedback selesai kecuali kirim input dan screenshot.

Legenda: `[x]` selesai, `[ ]` belum, `[~]` dikerjakan.

## Keputusan

- Python 3.12-3.15 (tested), uv, `mcp` Python SDK (`FastMCP` dari `mcp.server.fastmcp`), Pydantic v2. `requires-python = ">=3.12"` tanpa batas atas.
- Godot 4.3+ editor binary. Godot 3.x dan versi di bawah 4.3 ditolak.
- GDScript only. Tidak ada dukungan C#, GDExtension, C++, atau Rust.
- Daemon Godot persisten per project lewat TCP localhost dengan token. Protokol JSON-lines: request `{"id", "token", "method", "params"}`, response `{"id", "ok", "result"|"error"}`. Daemon menerima beberapa koneksi dan client reconnect tanpa restart.
- Working copy scene di memori daemon. `create_scene` menulis file awal; edit lain di memori sampai `save_scene`/`save_scene_as`.
- Autosave internal `.godot/gdmcp/recovery.scn` + `recovery.json` setelah mutasi; daemon crash restore working copy. Shutdown bersih menghapus recovery.
- Lock project memakai file advisory `.godot/gdmcp.lock`; daemon yang crash di-restart otomatis dan request diulang sekali.
- Path user wajib relatif dan harus resolve di dalam root project. Separator `\` dinormalisasi ke `/`.
- Python memakai `mypy --strict`; daemon GDScript memakai typed GDScript.
- Cross-platform: POSIX process group (Linux/macOS) dan Windows Job Object dengan fallback `taskkill`.
- Debug off default. Output game dibatasi dengan ring buffer dan cursor.
- `list_projects` dan scan project dibatasi kedalaman, jumlah entri, dan jumlah hasil; symlink dan folder berat (`.godot`, `.git`, `node_modules`, dll.) dilewati.
- `get_project_info` memakai cache TTL 5 detik dan bisa dipaksa refresh.
- `read_file`/`write_file`/`edit_file` hanya di dalam project, menolak `.godot` dan `.cs`, menulis atomik, dan mempertahankan line ending.
- `run_headless_check` menjalankan `godot --headless --check-only --script` per file GDScript dan memakai exit code.
- Tool UID (`get_uid`, `update_project_uids`) wajib Godot 4.4+; update default dry-run. UID teks dibuat di Python dengan encoding Godot, disisipkan ke header `.tscn`/`.tres`, lalu `--import` membuat sidecar `.uid` script/shader dan memperbarui cache. Hanya header file yang dibaca untuk UID embedded, bukan referensi `ext_resource`.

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
- [x] Unit test fondasi (137 unit test, 7 integration test Godot)

## Fase 2: Daemon dan tool scene

- [x] Protokol JSON-lines TCP dan handshake daemon (`src/gdmcp/daemon.py`, `src/gdmcp/daemon.gd`)
- [x] `daemon.gd`: lifecycle, auth, scene working copy
- [x] Crash detection, restart, recovery working copy, reconnect multi-koneksi, dan lock per project (`src/gdmcp/lock.py`)
- [x] `get_scene_tree`, `create_scene`, `open_scene`, `reload_scene`
- [x] `add_node` batch dengan typed properties
- [x] `set_node_property`, `remove_node`, `attach_script`
- [x] `save_scene`, `save_scene_as`
- [x] Integration test daemon (skip jika Godot tidak ada; lolos dengan Godot 4.3 dan 4.8; CI job integration memasang Godot di Linux/macOS/Windows)

## Fase 3: Project, proses, dan file

- [x] `godot_status`, `get_godot_version` (cache versi)
- [x] `list_projects`, `get_project_info` (bounded dan cached)
- [x] `launch_editor`, `run_project`, `stop_project`
- [x] `get_debug_output`, `wait_for_output`
- [x] `read_file`, `write_file`, `edit_file`
- [x] `search_project`, `list_resources`
- [x] `run_headless_check` (GDScript)
- [x] `get_uid`, `update_project_uids` (4.4+, dry-run default)
- [x] Unit test project/file/process/UID dan integration test Godot (output game, headless check, UID dengan Godot 4.4+; 4.3 skip UID)
- [x] Perbaikan lanjutan: paging `wait_for_output`, iterasi peer daemon, deteksi UID header-only, validasi sidecar, dan encoding UID Python

## Fase 4: Kualitas MCP dan rilis

- [x] Tool annotations (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) untuk semua tool
- [x] `outputSchema` eksplisit dan `structuredContent` untuk semua tool
- [x] Progress notification untuk `run_headless_check`, `update_project_uids`, dan `wait_for_output`
- [x] Cleanup SIGINT, SIGTERM, SIGHUP dengan shutdown bersih process dan daemon
- [x] Versi server dari metadata package
- [x] CI: ruff, mypy, pytest di Python 3.12-3.15 dan OS Linux/macOS/Windows, plus integration test Godot 4.3 dan 4.8 di semua OS (workflow siap, menunggu run GitHub pertama)
- [x] Dokumentasi penggunaan dan konfigurasi MCP client
- [x] Build wheel memuat `daemon.gd` dan `py.typed`

## Perbaikan Bug (feedback Flappy Bird)

### Fase 1: Bug kritis

- [x] Perbaiki schema output: field opsional memakai `X | None`, pisah `WaitForOutputResult`, dan semua key wajib diisi eksplisit (`godot_status`, `get_debug_output`, `wait_for_output`, `update_project_uids`, `launch_editor`, `run_project`)
- [x] Contract test semua 27 tool lewat `create_connected_server_and_client_session`, termasuk validasi `structuredContent`
- [x] `atomic_write_text` mempertahankan mode file lama dan file baru mengikuti umask (`0o666 & ~umask`)
- [x] `_decode_value` di daemon dan parser Python hanya menganggap dict sebagai typed wrapper jika `type` ada di daftar tipe dikenal; dict biasa seperti `{"type": "enemy"}` tetap dictionary
- [x] Proteksi dirty: `create_scene`, `open_scene`, `reload_scene` menolak working copy kotor kecuali `discard=true`; semua response mutasi menyertakan `dirty`
- [x] `_apply_properties` memvalidasi tipe hasil set dan menolak perubahan `name` langsung lewat `set_node_property`
- [x] `attach_script` memvalidasi script bisa di-load, `can_instantiate()`, dan kompatibel dengan node
- [x] Test unit dan integration untuk mode file, typed dict, dirty/discard, dan script invalid

### Fase 2: Fungsional inti dari feedback

- [x] Tool `run_scene` dan `run_script` untuk menjalankan scene tertentu dan script/test headless dengan stdout/stderr
- [~] Loop verifikasi visual: kirim input dan screenshot belum diimplementasikan (screenshot viewport masih di luar scope)
- [x] Argumen `run_project` (`--scene`, `--quit-after`, user args setelah `--`) dan tool `run_script`/`run_scene`
- [x] Resource: `create_resource`, `edit_resource`, assign Resource lebih luas (`.png`, `.tscn`, `.ogg`, `.ttf`, `.gd`, dll.), dan inline resource (`resource_type` + `properties`)
- [x] Typed value lengkap: `Rect2`, `Transform2D`, `Transform3D`, `Basis`, `Quaternion`, `Plane`, `AABB`, `Projection`, `Packed*Array`, typed array (`element_type`), dan inline resource
- [x] Test unit dan integration untuk typed value, resource, `run_scene`, dan `run_script` (Godot 4.3 dan 4.8)

### Fase 3: Operasi file, node, dan guard editor

- [ ] Delete/move/rename file
- [ ] Rename/duplicate/reparent node
- [ ] Batch `set_node_property`
- [ ] Group dan signal
- [ ] Edit `project.godot`, input map, autoload
- [ ] Hapus scene
- [ ] Filter `get_scene_tree` per node/property agar hemat token
- [ ] Guard sinkronisasi editor: save daemon vs scene editor yang belum disimpan
- [ ] Invalidasi cache script daemon setelah `write_file`

### Fase 4: Perbaikan daemon

- [ ] Ganti busy loop `OS.delay_msec(1)` di `_on_frame` dengan Timer agar daemon idle tidak makan ~2% CPU
- [x] Validasi `attach_script` (script valid, bisa di-instantiate, kompatibel dengan node) — selesai di Fase 1

## Di luar scope

- Screenshot viewport
- `resave_resources`
- Fallback one-shot untuk operasi scene
- C#, GDExtension, C++, Rust
- Godot 3.x dan Godot <4.3
