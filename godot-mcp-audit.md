# Audit: godot-mcp (Coding-Solo/godot-mcp v0.1.1)

Tanggal: 2026-12-17
Repo: `/home/arief/Documents/godot-mcp`
Cakupan: `src/index.ts` (2221 baris), `src/scripts/godot_operations.gd` (1186 baris), `package.json`, `scripts/build.js`, `tsconfig.json`.
Tujuan dokumen: daftar masalah lengkap sebagai input untuk membangun MCP server Godot pengganti.

Catatan: Godot tidak terpasang di mesin audit, jadi angka latency adalah estimasi dari alur kode, bukan benchmark.

---

## 1. Performa / Latency

### 1.1 Setiap operasi spawn proses Godot baru (dampak terbesar)
- Lokasi: `src/index.ts:484-543` (`executeOperation`), khususnya `:511-528`.
- Setiap `create_scene`, `add_node`, `load_sprite`, `export_mesh_library`, `save_scene`, `get_uid`, `update_project_uids` menjalankan:
  `godot --headless --path <project> --script <operations.gd> <operation> <json>`
- Biaya per panggilan: startup engine + scan filesystem project + import resource + parsing GDScript. Estimasi 1-3 detik per panggilan untuk project kecil, 10+ detik untuk project besar.
- Tidak ada batching: 10 `add_node` = 10 spawn.
- Tidak ada daemon atau session.

### 1.2 Debug output Godot selalu aktif
- Lokasi: `src/index.ts:27` — `const GODOT_DEBUG_MODE: boolean = true;` hardcoded, tidak bisa di-override lewat env atau config (constructor hanya set variabel lokal `godotDebugMode`, tidak dipakai; lihat 2.10).
- Akibat: flag `--debug-godot` selalu dikirim, script GDScript mencetak puluhan baris `[DEBUG]` per operasi (path, env, hasil pack, dll).
- Output itu masuk ke respons tool (`Output: ${stdout}`), jadi token LLM terbuang dan respons sulit dibaca.
- Flag `--debug-godot` bukan flag resmi Godot; hanya dikenali oleh script karena script memeriksa `OS.get_cmdline_args()`.

### 1.3 Spawn `godot --version` berulang tanpa cache
- Lokasi: `src/index.ts:2020` (`handleGetUid`), `:2120` (`handleUpdateProjectUids`), `:1430` (`handleGetProjectInfo`), `:265` (`isValidGodotPath`).
- Setiap panggilan tool tersebut spawn proses Godot hanya untuk cek versi. Hasil tidak pernah di-cache.

### 1.4 Auto-detect path Godot sequential dan mahal
- Lokasi: `src/index.ts:304-342` + `isValidGodotPath` `:247-275`.
- Kandidat dicek satu per satu; tiap kandidat yang ada di disk di-spawn `--version`. Di startup server bisa menambah beberapa detik.
- Cache `validatedPaths` ada, tapi hanya berlaku setelah spawn.

### 1.5 `get_project_info` scan seluruh project tiap panggilan
- Lokasi: `src/index.ts:1321-1376` (`getProjectStructureAsync`), dipanggil `:1433`.
- `getProjectStructureAsync` sebenarnya sinkron: `readdirSync` rekursif di dalam `new Promise`. Event loop terblokir; nama "Async" menyesatkan.
- Tidak ada cache, tidak ada batas kedalaman, tidak ada exclude folder (hanya skip dotfile). Project dengan `node_modules` atau build output besar akan lambat.

### 1.6 `list_projects` rekursif sinkron tanpa batas
- Lokasi: `src/index.ts:603-661` (`findGodotProjects`), dipanggil `:1295`.
- Rekursi sinkron via `readdirSync`; tidak ada batas kedalaman, jumlah entri, atau timeout.

### 1.7 `resave_resources` load + resave semua resource
- Lokasi: `src/scripts/godot_operations.gd:962` (`resave_resources`), `find_files` `:870`.
- Me-load dan menyimpan ulang semua `.tscn`, `.gd`, `.shader`, `.gdshader`. Mahal untuk project besar dan berjalan dalam satu spawn tanpa progress notification.

### 1.8 Dead code yang membebani
- `src/index.ts:550-595` (`getProjectStructure`, versi sinkron non-rekursif) tidak pernah dipanggil.
- `src/index.ts:76-92` (`parameterMappings`) + `normalizeParameters` `:424-450` + `convertCamelToSnakeCase` `:457-475`: tiga lapis konversi parameter. Sebagian mapping no-op (`scene` -> `scene`, `directory` -> `directory`).

---

## 2. Bug Fungsional

### 2.1 `require('fs')` di modul ESM — nama project tidak pernah terbaca
- Lokasi: `src/index.ts:1438` (`handleGetProjectInfo`), juga ada di `build/index.js:1209`.
- `package.json` `"type": "module"`, jadi `require` undefined -> ReferenceError.
- Error ditangkap `catch` di `:1445` dan hanya di-log debug. Hasil: `projectName` selalu fallback ke `basename(projectPath)`; regex `config/name="..."` tidak pernah jalan.

### 2.2 Output proses hilang saat proses exit/crash
- Lokasi: `src/index.ts:1117-1122` (`process.on('exit')` di `handleRunProject`) dan `:1124-1129` (`error`).
- Saat Godot exit, `this.activeProcess = null`. Array `output`/`errors` ikut hilang.
- `handleGetDebugOutput` (`:1157-1183`) menolak jika `activeProcess` null -> "No active Godot process".
- Akibat: justru setelah game crash (saat output paling dibutuhkan), output tidak bisa diambil.

### 2.3 Exit code dibuang; deteksi error pakai substring rapuh
- Lokasi: `src/index.ts:531-542` (`executeOperation` catch mengembalikan stdout/stderr, exit code hilang).
- Semua handler memeriksa `if (stderr && stderr.includes('Failed to'))` (`:1530`, `:1633`, `:1737`, `:1832`, `:1930`, `:2041`, `:2141`).
- GDScript kadang menulis error tanpa frasa "Failed to" (mis. `printerr("Could not find script for class: ...")`, parse error, error engine). Kasus itu dilaporkan sebagai **sukses** dengan teks "successfully".
- Sebaliknya warning stderr yang kebetulan mengandung "Failed to" dianggap gagal.

### 2.4 `properties` di `add_node` ikut di-snake_case-kan
- Lokasi: `src/index.ts:457-475` (`convertCamelToSnakeCase` rekursif ke semua nested object), dipanggil `:493`.
- `params.properties` berisi nama property node Godot. Nama camelCase (mis. `myCustomProp`) diubah jadi `my_custom_prop`, sehingga `set()` mengenai property yang salah atau tidak ada.
- `normalizeParameters` (`:441-442`) juga rekursif ke nested object.

### 2.5 Validasi path tidak mencegah escape dari project
- Lokasi: `src/index.ts:207-215` (`validatePath`).
- Hanya menolak `..`. Path absolut seperti `/etc/passwd` lolos.
- `join(projectPath, scenePath)` (`:1603`, `:1704`, `:1716`, `:1807`, `:1906`, `:2011`) dengan argumen absolut akan keluar dari `projectPath`.
- Tidak ada `path.resolve` + cek `resolved.startsWith(resolvedProject + sep)`.
- Sebaliknya, `..` di nama file/folder valid (mis. `foo..bar.tscn`) ditolak — false positive.

### 2.6 Output debug tanpa batas + respons duplikat
- Lokasi: `src/index.ts:1101-1115` (push ke array tanpa cap), `:1172-1179` (`get_debug_output` mengembalikan seluruh array setiap panggilan).
- Memory leak untuk proses game yang lama berjalan.
- Setiap polling mengembalikan output lama + baru; agent menghabiskan token untuk output yang sama berulang. Tidak ada cursor/incremental.

### 2.7 Config `debugMode`/`godotDebugMode` dari constructor tidak dipakai
- Lokasi: `src/index.ts:106-118` — variabel lokal `debugMode` dan `godotDebugMode` di-set tapi tidak pernah disimpan ke field atau dipakai. `logDebug` (`:169`) memakai konstanta global `DEBUG_MODE`, `executeOperation` (`:522`) memakai konstanta global `GODOT_DEBUG_MODE`.

### 2.8 Versi server hardcode salah
- Lokasi: `src/index.ts:142` — `version: '0.1.0'`, padahal `package.json` `0.1.1`.

### 2.9 `launch_editor` tidak melacak proses
- Lokasi: `src/index.ts:1020-1035` — proses editor di-spawn tanpa disimpan. Tidak bisa di-stop via MCP, dan saat server exit editor tetap jalan (tidak selalu buruk, tapi tidak ada kontrol).

### 2.10 `stop_project` kill tanpa eskalasi / process group
- Lokasi: `src/index.ts:1200` — `this.activeProcess.process.kill()` hanya SIGTERM.
- Tidak ada `detached: true` + kill process group, jadi child process Godot bisa tertinggal.
- Tidak ada timeout tunggu lalu SIGKILL.
- `run_project` `:1087` juga kill proses lama dengan cara sama tanpa menunggu selesai.

### 2.11 Cleanup hanya SIGINT
- Lokasi: `src/index.ts:158-161` — hanya `SIGINT`. Tidak ada `SIGTERM`, `SIGHUP`, `beforeExit`, atau handler `uncaughtException`/`unhandledRejection`.
- `cleanup` memanggil `this.server.close()` tanpa timeout.

### 2.12 Tidak ada timeout pada operasi Godot
- Lokasi: `src/index.ts:528` — `execFileAsync(this.godotPath!, args)` tanpa opsi `timeout`.
- Hanya `handleGetProjectInfo` yang memberi `{ timeout: 10000 }` (`:1429`).
- Operasi yang hang (scene loop, dialog, deadlock import) menggantung tool selamanya.

### 2.13 Beberapa handler tidak memanggil `detectGodotPath`
- `handleRunProject` (`:1097`) memakai `this.godotPath!` tanpa memastikan sudah terisi; hanya aman karena `run()` mendeteksi saat startup. Jika path berubah/None, spawn gagal.

### 2.14 `validateClassName` hanya cek sintaks identifier
- Lokasi: `src/index.ts:222-225`.
- Menerima nama apa pun yang cocok `^[A-Za-z_][A-Za-z0-9_]*$`, termasuk nama class yang tidak ada. Error baru muncul di GDScript dan (lihat 2.3) bisa dilaporkan sukses.

### 2.15 `resave_resources` destruktif tanpa proteksi
- Lokasi: `src/scripts/godot_operations.gd:962-1089`.
- Menyimpan ulang semua scene/script di project. Bisa mengubah format file, menghapus komentar/format manual, dan tidak ada mode dry-run atau backup.

---

## 3. Keamanan

### 3.1 Path traversal via absolute path
- Lihat 2.5. `projectPath` memang boleh absolut (diperlukan), tapi `scenePath`, `nodePath`, `texturePath`, `outputPath`, `filePath` harus dipaksa relatif di dalam project. Saat ini bisa absolut.

### 3.2 `load()` pada nilai property string `res://...`
- Lokasi: `src/scripts/godot_operations.gd:521-525`.
- Nilai property string yang diawali `res://` di-`load()` menjadi Resource. Terbatas pada `res://`, jadi tidak bisa memuat file sistem, tapi tetap memungkinkan memuat script/resource arbitrer di dalam project (mis. memuat `.gd` sebagai Resource). Risiko rendah; perlu allowlist tipe atau ekstensi.

### 3.3 `resave_resources` + `project_path` dari parameter
- Lokasi: `src/scripts/godot_operations.gd:962-970`. `project_path` dari parameter di-`res://`-kan, lalu `find_files` rekursif. Path dengan `res://../` bisa keluar dari project secara logis di Godot. Validasi di TS hanya menolak `..` pada `projectPath`, bukan `res://..` internal.

### 3.4 `get_script_by_name` / `instantiate_class`
- Lokasi: `src/scripts/godot_operations.gd:95-162`.
- Sudah diperketat (commit d4cc0f9): hanya nama class global, bukan path. `validateClassName` di TS dan `ClassDB` di GDScript membatasi. Tidak ada temuan baru.

### 3.5 Catatan positif
- `execFile` dengan array argumen (`:511-528`, `:1020`, `:1097`) — mitigasi shell injection sudah benar.
- `DEBUG` log ke stderr, bukan stdout — tidak merusak JSON-RPC.

---

## 4. Kualitas MCP / SDK

### 4.1 SDK sangat lama
- `package.json`: `@modelcontextprotocol/sdk` `0.6.0`. SDK 1.x menyediakan `registerTool`, `outputSchema`, `structuredContent`, tool annotations, dan error handling yang lebih baik.

### 4.2 Tidak ada tool annotations
- Tidak ada `readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`. Client tidak bisa membedakan `get_uid` (read-only) dari `resave_resources` (destruktif).

### 4.3 Tidak ada output terstruktur
- Semua hasil dikembalikan sebagai satu blok `text` berisi JSON-string atau pesan bebas. Tidak ada `outputSchema` / `structuredContent`. Agent harus parse ulang.

### 4.4 Tidak ada progress notification
- Operasi lama (`resave_resources`, `export_mesh_library`, `update_project_uids`) tidak mengirim `notifications/progress`. Client tidak tahu apakah masih jalan atau hang.

### 4.5 Validasi input minimal
- Argumen bertipe `any` (`args: any` di semua handler). Tidak ada validasi JSON Schema runtime; MCP SDK tidak memvalidasi otomatis di versi ini.
- Parameter wajib dicek manual per handler dengan pesan berbeda-beda.

### 4.6 Error handling tidak konsisten
- `createErrorResponse` mengembalikan `isError: true` (baik), tapi `McpError` hanya dipakai untuk unknown tool (`:962`). Handler lain melempar error mentah yang bisa muncul sebagai internal error.
- Pesan error selalu disertai "Possible solutions" statis yang kadang tidak relevan.

### 4.7 Parameter naming ganda
- Menerima snake_case dan camelCase lewat mapping manual. Dokumentasi schema hanya camelCase. Tidak ada normalisasi generic untuk key snake yang tidak ada di mapping (mis. `node_path` ada, tapi key lain bisa lolos apa adanya).

---

## 5. Fitur yang Kurang untuk Workflow AI

Tool yang ada: `launch_editor`, `run_project`, `get_debug_output`, `stop_project`, `get_godot_version`, `list_projects`, `get_project_info`, `create_scene`, `add_node`, `load_sprite`, `export_mesh_library`, `save_scene`, `get_uid`, `update_project_uids`.

Tidak ada:
- **Baca scene tree** (`get_scene_tree`): agent tidak tahu node path sebelum `add_node`/`load_sprite`; harus menebak.
- **Baca/tulis/edit file** (GDScript, shader, project.godot, scene sebagai teks): agent tidak bisa membuat script atau mengubah konfigurasi.
- **Attach script / set script property** ke node.
- **Hapus node, ubah/move node, ubah property node**.
- **Jalankan headless test / parse check**: `godot --headless --check-only --script`, atau test runner.
- **Screenshot viewport / render**.
- **Search/grep project** (cari symbol, file).
- **Batch operation**: satu panggilan untuk beberapa node/operasi.
- **Incremental debug output** (cursor, `since`).
- **Wait for output / wait for condition** (tunggu game print tertentu atau selesai start).
- **Stop/pause yang bersih** (SIGINT dulu, lalu SIGKILL).
- **Resource/asset listing** (daftar texture, scene, script dengan metadata).

Keterbatasan operasi yang ada:
- `add_node` hanya `set()` nilai literal JSON; tidak mendukung typed value (`Vector2`, `Color`, `NodePath`, `Array[Node]`), tidak mendukung `owner` lintas scene.
- `load_sprite` hanya Sprite2D/Sprite3D/TextureRect (klaim di pesan error).
- `save_scene` dengan `new_path` mem-pack ulang seluruh scene; tidak ada mode "save as" yang mempertahankan referensi UID.
- `get_uid` hanya 4.4+, tapi cek versi memakai binary editor, bukan versi project.

---

## 6. Test, Build, dan CI

### 6.1 Tidak ada test
- Tidak ada folder `tests/` (CONTRIBUTING menyebut `tests/ (future)`).
- `package.json` tidak punya script `test`.
- Tidak ada test regresi untuk `validatePath` dan `validateClassName`, padahal dua perbaikan RCE terakhir menyentuh area itu.

### 6.2 Tidak ada CI
- Tidak ada `.github/workflows/`.
- Tidak ada lint (eslint/prettier), tidak ada typecheck di CI.

### 6.3 Build
- `scripts/build.js` hanya copy GDScript ke `build/scripts/` dan chmod. Tidak ada sourcemap.
- `tsconfig.json` `allowJs: true` tidak diperlukan.
- `build/index.js` ikut di-commit (ada di repo), rawan drift dengan `src/`.

### 6.4 Dokumentasi
- README menyebut `DEBUG=true` untuk log detail, tapi `logDebug` di `src/index.ts:169` selalu cek `DEBUG_MODE` global, bukan config. Konsisten untuk env, tapi config constructor tidak berfungsi (lihat 2.7).

---

## 7. Rekomendasi untuk MCP Pengganti

### 7.1 Arsitektur inti
1. **Daemon Godot persisten** (prioritas #1): satu proses Godot (`SceneTree`/`MainLoop`) hidup selama MCP hidup, komunikasi JSON-lines lewat stdin/stdout atau TCP lokal.
   - Startup sekali, operasi berikutnya milidetik.
   - Hindari spawn per operasi.
   - Tangani crash daemon: auto-restart + buffer output terakhir.
2. **Fallback**: jika daemon gagal, boleh spawn one-shot dengan timeout ketat.
3. **Batch tool** sebagai alternatif: `apply_operations` menerima array operasi, satu spawn.

### 7.2 Perbaikan wajib dari daftar di atas
- Simpan output proses yang sudah exit (jangan null-kan sebelum dibaca).
- Cek exit code, jangan andalkan substring stderr.
- Timeout default untuk semua perintah (mis. 30-60 detik, bisa dikonfigurasi) + kill escalation (SIGINT -> SIGTERM -> SIGKILL, process group).
- Validasi path: resolve + pastikan di dalam project untuk semua path relatif; tolak absolut; jangan tolak `..` di nama file valid.
- Jangan konversi key di dalam `properties` / data user.
- Cache versi Godot sekali.
- Debug output off by default; log internal ke stderr saja, jangan ke respons.
- Cap output (mis. N KB / M baris) + cursor incremental untuk debug output.
- Cleanup di SIGINT, SIGTERM, beforeExit.
- Versi server diambil dari `package.json`.

### 7.3 Tool yang sebaiknya ada di versi baru
- `godot_status` / `get_godot_version`
- `list_projects`, `get_project_info` (cached)
- `launch_editor`, `run_project`, `stop_project`
- `get_debug_output` (incremental, cursor) + `wait_for_output` (opsional)
- `get_scene_tree`, `create_scene`, `add_node` (batch + typed properties), `set_node_property`, `remove_node`, `save_scene`, `save_scene_as`
- `read_file`, `write_file`, `edit_file` (dibatasi ke project)
- `attach_script`
- `run_headless_check` / `run_tests`
- `screenshot` (opsional)
- `search_project` / `list_resources`
- `get_uid`, `update_project_uids` (dengan dry-run untuk update)

### 7.4 Kualitas MCP
- Upgrade SDK ke 1.x.
- Tool annotations (`readOnlyHint`, `destructiveHint`).
- `outputSchema` + `structuredContent` untuk hasil.
- Progress notification untuk operasi lama.
- Validasi input via JSON Schema / zod.
- Satu gaya penamaan parameter (camelCase di schema, normalisasi di boundary).
- Error terstruktur: kode, pesan, saran.

### 7.5 Test & CI
- Unit test untuk validasi path, konversi parameter, parsing versi, output buffering.
- Test integrasi dengan Godot headless (skip jika binary tidak ada).
- CI: `tsc --noEmit`, test, build.
- Jangan commit `build/`; publish via npm.

---

## 8. Prioritas

| Prioritas | Item |
|---|---|
| P0 | Bug 2.1 (`require`), 2.2 (output hilang), 2.3 (exit code), 2.4 (`properties`), 2.5 (path escape) |
| P0 | Timeout + kill escalation + cleanup SIGTERM (2.10, 2.11, 2.12) |
| P1 | Daemon persisten / batch (1.1), cache versi (1.3), debug off default (1.2), cap + cursor output (2.6) |
| P1 | Validasi input, error terstruktur, tool annotations, outputSchema |
| P2 | Tool baru: scene tree, file read/write, attach script, headless check |
| P2 | Upgrade SDK 1.x, progress notification |
| P3 | Test + CI, hapus dead code, rapikan konversi parameter |
