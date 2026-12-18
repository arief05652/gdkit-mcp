extends SceneTree

const PROTOCOL_VERSION: int = 1
const MAX_REQUEST_BYTES: int = 16 * 1024 * 1024
const RECOVERY_DIR: String = "res://.godot/gdmcp"
const RECOVERY_SCENE: String = "res://.godot/gdmcp/recovery.scn"
const RECOVERY_META: String = "res://.godot/gdmcp/recovery.json"
const SCENE_EXTENSIONS: Array[String] = ["tscn", "scn"]
const RESOURCE_EXTENSIONS: Array[String] = [
	"tres",
	"res",
	"theme",
	"material",
	"gdshader",
	"shader",
	"gdshaderinc",
	"tscn",
	"scn",
	"png",
	"jpg",
	"jpeg",
	"webp",
	"svg",
	"bmp",
	"tga",
	"ogg",
	"wav",
	"mp3",
	"ttf",
	"otf",
	"gd",
]
const EDITABLE_RESOURCE_EXTENSIONS: Array[String] = ["tres", "res", "theme", "material"]
const INPUT_MOUSE_BUTTONS: Dictionary = {
	"left": MOUSE_BUTTON_LEFT,
	"right": MOUSE_BUTTON_RIGHT,
	"middle": MOUSE_BUTTON_MIDDLE,
	"wheel_up": MOUSE_BUTTON_WHEEL_UP,
	"wheel_down": MOUSE_BUTTON_WHEEL_DOWN,
	"wheel_left": MOUSE_BUTTON_WHEEL_LEFT,
	"wheel_right": MOUSE_BUTTON_WHEEL_RIGHT,
	"xbutton1": MOUSE_BUTTON_XBUTTON1,
	"xbutton2": MOUSE_BUTTON_XBUTTON2,
}
const TYPED_VALUE_NAMES: Array[String] = [
	"Vector2",
	"Vector2i",
	"Vector3",
	"Vector3i",
	"Vector4",
	"Vector4i",
	"Rect2",
	"Rect2i",
	"Transform2D",
	"Transform3D",
	"Basis",
	"Quaternion",
	"Plane",
	"AABB",
	"Projection",
	"Color",
	"NodePath",
	"StringName",
	"Array",
	"Dictionary",
	"Resource",
	"PackedByteArray",
	"PackedInt32Array",
	"PackedInt64Array",
	"PackedFloat32Array",
	"PackedFloat64Array",
	"PackedStringArray",
	"PackedVector2Array",
	"PackedVector3Array",
	"PackedVector4Array",
	"PackedColorArray",
]
const INTERNAL_PROPERTIES: Array[String] = [
	"name",
	"owner",
	"scene_file_path",
	"multiplayer",
	"script",
	"editor_description",
	"unique_name_in_owner",
	"resource_local_to_scene",
	"resource_name",
	"resource_path",
	"resource_scene_unique_id",
]

class PeerConnection:
	var peer: StreamPeerTCP
	var buffer: PackedByteArray = PackedByteArray()
	var closed: bool = false

	func _init(connection: StreamPeerTCP) -> void:
		peer = connection


var _server: TCPServer = TCPServer.new()
var _peers: Array[PeerConnection] = []
var _token: String = ""
var _port: int = 0
var _root: Node = null
var _scene_path: String = ""
var _inherited_base_path: String = ""
var _scene_disk_hash: String = ""
var _dirty: bool = false
var _started_msec: int = 0
var _shutdown_requested: bool = false
var _clean_shutdown: bool = false


func _initialize() -> void:
	_token = OS.get_environment("GDMCP_DAEMON_TOKEN")
	var port_text: String = OS.get_environment("GDMCP_DAEMON_PORT")
	_port = int(port_text)
	if _token.is_empty() or _port <= 0 or _port > 65535:
		printerr("gdmcp daemon: missing token or invalid port")
		quit(2)
		return
	var err: int = _server.listen(_port, "127.0.0.1")
	if err != OK:
		printerr("gdmcp daemon: listen failed: ", err)
		quit(3)
		return
	_started_msec = Time.get_ticks_msec()
	_restore_recovery()
	print("gdmcp daemon listening on 127.0.0.1:", _port)
	var timer: Timer = Timer.new()
	timer.wait_time = 0.01
	timer.autostart = true
	timer.timeout.connect(_poll)
	root.add_child(timer)


func _finalize() -> void:
	for state in _peers:
		state.closed = true
		state.peer.disconnect_from_host()
		state.buffer.clear()
	_peers.clear()
	_server.stop()
	if _root != null:
		_root.free()
		_root = null
	if _clean_shutdown:
		_clear_recovery()


func _poll() -> void:
	while _server.is_connection_available():
		var connection: StreamPeerTCP = _server.take_connection()
		if connection != null:
			_peers.append(PeerConnection.new(connection))
	var snapshot: Array[PeerConnection] = _peers.duplicate()
	for state in snapshot:
		if state.closed or not _peers.has(state):
			continue
		state.peer.poll()
		if state.peer.get_status() != StreamPeerTCP.STATUS_CONNECTED:
			_close_peer(state)
			continue
		var available: int = state.peer.get_available_bytes()
		if available > 0:
			var chunk: Array = state.peer.get_partial_data(mini(available, 65536))
			var err: int = int(chunk[0])
			if err == OK:
				var data: PackedByteArray = chunk[1]
				if not data.is_empty():
					state.buffer.append_array(data)
					_process_peer_buffer(state)
		if not state.closed and state.buffer.size() > MAX_REQUEST_BYTES:
			_send_response(state, {"id": null, "ok": false, "error": _error_dict("invalid_argument", "Request exceeds maximum line size")})
			_close_peer(state)
	if _shutdown_requested:
		_shutdown_now()


func _close_peer(state: PeerConnection) -> void:
	if state.closed:
		return
	state.closed = true
	state.peer.disconnect_from_host()
	state.buffer.clear()
	_peers.erase(state)


func _process_peer_buffer(state: PeerConnection) -> void:
	while not state.closed:
		var newline: int = state.buffer.find(10)
		if newline < 0:
			return
		var line_bytes: PackedByteArray = state.buffer.slice(0, newline)
		state.buffer = state.buffer.slice(newline + 1)
		if line_bytes.size() > MAX_REQUEST_BYTES:
			_send_response(state, {"id": null, "ok": false, "error": _error_dict("invalid_argument", "Request exceeds maximum line size")})
			continue
		var line: String = line_bytes.get_string_from_utf8()
		if not line.strip_edges().is_empty():
			_handle_line(state, line)


func _send_response(state: PeerConnection, response: Dictionary) -> void:
	if state.closed or state.peer.get_status() != StreamPeerTCP.STATUS_CONNECTED:
		return
	var line: String = JSON.stringify(response) + "\n"
	state.peer.put_data(line.to_utf8_buffer())


func _shutdown_now() -> void:
	_clean_shutdown = true
	_clear_recovery()
	for state in _peers:
		state.closed = true
		state.peer.disconnect_from_host()
		state.buffer.clear()
	_peers.clear()
	_server.stop()
	quit(0)


func _error_dict(code: String, message: String, hint: String = "") -> Dictionary:
	var error: Dictionary = {"code": code, "message": message}
	if not hint.is_empty():
		error["hint"] = hint
	return error


func _ok(result: Variant = {}) -> Dictionary:
	return {"ok": true, "result": result}


func _fail(code: String, message: String, hint: String = "") -> Dictionary:
	return {"ok": false, "error": _error_dict(code, message, hint)}


func _handle_line(state: PeerConnection, line: String) -> void:
	var parsed: Variant = JSON.parse_string(line)
	if typeof(parsed) != TYPE_DICTIONARY:
		_send_response(state, {"id": null, "ok": false, "error": _error_dict("invalid_argument", "Request must be a JSON object")})
		return
	var request: Dictionary = parsed
	var request_id: Variant = request.get("id", null)
	if typeof(request_id) == TYPE_FLOAT and float(request_id) == floor(float(request_id)):
		request_id = int(request_id)
	var token: Variant = request.get("token", null)
	if typeof(token) != TYPE_STRING or token != _token:
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("unauthorized", "Authentication failed", "Use the token from the daemon handshake.")})
		_close_peer(state)
		return
	var method: Variant = request.get("method", null)
	if typeof(method) != TYPE_STRING or str(method).is_empty():
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("invalid_argument", "Request method must be a non-empty string")})
		return
	var params_raw: Variant = request.get("params", {})
	var params: Dictionary = {}
	if typeof(params_raw) == TYPE_DICTIONARY:
		params = params_raw
	elif params_raw != null:
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("invalid_argument", "Request params must be an object")})
		return
	var outcome: Dictionary = _dispatch(str(method), params)
	if outcome.get("ok", false):
		_send_response(state, {"id": request_id, "ok": true, "result": outcome.get("result", {})})
	else:
		_send_response(state, {"id": request_id, "ok": false, "error": outcome.get("error", _error_dict("godot_error", "Daemon request failed"))})


func _dispatch(method: String, params: Dictionary) -> Dictionary:
	match method:
		"hello":
			return _handle_hello()
		"get_uid":
			return _handle_get_uid(params)
		"get_scene_tree":
			return _handle_get_scene_tree(params)
		"get_class_info":
			return _handle_get_class_info(params)
		"get_resource":
			return _handle_get_resource(params)
		"create_scene":
			return _handle_create_scene(params)
		"open_scene":
			return _handle_open_scene(params)
		"reload_scene":
			return _handle_reload_scene(params)
		"add_node":
			return _handle_add_node(params)
		"set_node_property":
			return _handle_set_node_property(params)
		"set_node_properties":
			return _handle_set_node_properties(params)
		"remove_node":
			return _handle_remove_node(params)
		"rename_node":
			return _handle_rename_node(params)
		"duplicate_node":
			return _handle_duplicate_node(params)
		"reparent_node":
			return _handle_reparent_node(params)
		"instantiate_scene":
			return _handle_instantiate_scene(params)
		"create_inherited_scene":
			return _handle_create_inherited_scene(params)
		"add_node_group":
			return _handle_add_node_group(params)
		"remove_node_group":
			return _handle_remove_node_group(params)
		"connect_signal":
			return _handle_connect_signal(params)
		"disconnect_signal":
			return _handle_disconnect_signal(params)
		"attach_script":
			return _handle_attach_script(params)
		"invalidate_script":
			return _handle_invalidate_script(params)
		"save_scene":
			return _handle_save_scene(params)
		"save_scene_as":
			return _handle_save_scene_as(params)
		"delete_scene":
			return _handle_delete_scene(params)
		"file_deleted":
			return _handle_file_deleted(params)
		"create_resource":
			return _handle_create_resource(params)
		"edit_resource":
			return _handle_edit_resource(params)
		"get_scene_status":
			return _handle_get_scene_status()
		"close_scene":
			return _handle_close_scene(params)
		"create_animation":
			return _handle_create_animation(params)
		"list_audio_buses":
			return _handle_list_audio_buses()
		"set_audio_bus":
			return _handle_set_audio_bus(params)
		"create_theme":
			return _handle_create_theme(params)
		"edit_theme":
			return _handle_edit_theme(params)
		"get_project_setting":
			return _handle_get_project_setting(params)
		"set_project_setting":
			return _handle_set_project_setting(params)
		"set_input_action":
			return _handle_set_input_action(params)
		"remove_input_action":
			return _handle_remove_input_action(params)
		"get_input_action":
			return _handle_get_input_action(params)
		"set_autoload":
			return _handle_set_autoload(params)
		"remove_autoload":
			return _handle_remove_autoload(params)
		"list_autoloads":
			return _handle_list_autoloads()
		"shutdown":
			_shutdown_requested = true
			return _ok({"shutdown": true})
		_:
			return _fail("invalid_argument", "Unknown method: " + method)


func _handle_hello() -> Dictionary:
	var version: Dictionary = Engine.get_version_info()
	return _ok({
		"protocol": PROTOCOL_VERSION,
		"pid": OS.get_process_id(),
		"godot_version": str(version.get("string", "")),
		"has_scene": _root != null,
		"scene_path": _scene_path if not _scene_path.is_empty() else null,
		"dirty": _dirty,
	})


func _handle_get_scene_status() -> Dictionary:
	return _ok({
		"has_scene": _root != null,
		"scene_path": _scene_path if not _scene_path.is_empty() else null,
		"dirty": _dirty,
	})


func _handle_close_scene(params: Dictionary) -> Dictionary:
	var guard: Dictionary = _dirty_guard(params)
	if not guard.get("ok", false):
		return guard
	_clear_scene()
	return _ok({"closed": true, "dirty": false})


func _handle_get_uid(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_any_res_path(params.get("path", null), "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Resource not found: " + path, "Check the path and try again.")
	var uid: int = ResourceLoader.get_resource_uid(path)
	if uid == -1:
		return _ok({"path": path, "uid": null})
	return _ok({"path": path, "uid": ResourceUID.id_to_text(uid)})


func _validate_any_res_path(raw: Variant, label: String) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", label + " path must be a string")
	var path: String = raw
	if not path.begins_with("res://"):
		return _fail("invalid_argument", label + " path must use res://")
	var relative: String = path.substr(6)
	if relative.is_empty() or relative.begins_with("/") or relative.contains("\\"):
		return _fail("invalid_argument", label + " path must stay inside the project", "Use res://relative/path.")
	var parts: PackedStringArray = relative.split("/")
	if parts.is_empty() or parts[0] == ".godot":
		return _fail("invalid_argument", "Path inside .godot is managed by Godot", "Choose a path outside .godot.")
	for part in parts:
		if part.is_empty() or part == "." or part == ".." or part.contains(":"):
			return _fail("outside_project" if part == ".." else "invalid_argument", "Invalid " + label + " path: " + path)
	return _ok(path)


func _require_scene() -> Dictionary:
	if _root == null:
		return _fail("invalid_argument", "No scene is open", "Call create_scene or open_scene first.")
	return _ok({})


func _dirty_guard(params: Dictionary) -> Dictionary:
	var discard_raw: Variant = params.get("discard", false)
	if typeof(discard_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "discard must be a boolean")
	if _dirty and not bool(discard_raw):
		return _fail("invalid_argument", "Current scene has unsaved changes", "Call save_scene or pass discard=true to discard unsaved edits.")
	return _ok({})


func _validate_res_path(raw: Variant, extensions: Array[String], label: String) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", label + " path must be a string")
	var path: String = raw
	if not path.begins_with("res://"):
		return _fail("invalid_argument", label + " path must use res://")
	var relative: String = path.substr(6)
	if relative.is_empty() or relative.begins_with("/") or relative.contains("\\"):
		return _fail("invalid_argument", label + " path must stay inside the project", "Use res://relative/path.")
	var parts: PackedStringArray = relative.split("/")
	if parts.is_empty() or parts[0] == ".godot":
		return _fail("invalid_argument", "Path inside .godot is managed by Godot", "Choose a path outside .godot.")
	for part in parts:
		if part.is_empty() or part == "." or part == ".." or part.contains(":"):
			return _fail("outside_project" if part == ".." else "invalid_argument", "Invalid " + label + " path: " + path)
	var extension: String = relative.get_extension().to_lower()
	if not extensions.has(extension):
		return _fail("invalid_argument", "Unsupported " + label + " extension: " + extension, "Allowed extensions: " + ", ".join(extensions))
	return _ok(path)


func _validate_node_name(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", "Node name must be a string")
	var name: String = raw
	if name.is_empty() or name == "." or name == "..":
		return _fail("invalid_argument", "Node name must be non-empty and not . or ..")
	for bad in ["/", "\\", ":", "@", "\"", "%", "\n", "\r", "\t"]:
		if name.contains(bad):
			return _fail("invalid_argument", "Invalid character in node name: " + name, "Avoid / \\ : @ \" % and control characters.")
	return _ok(name)


func _validate_node_path(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", "Node path must be a string")
	var text: String = raw
	if text.is_empty() or text == ".":
		return _ok(".")
	if text.begins_with("/") or text.begins_with("\\") or text.contains("\\"):
		return _fail("invalid_argument", "Node path must be relative to the scene root: " + text)
	while text.begins_with("./"):
		text = text.substr(2)
	if text.is_empty() or text == ".":
		return _ok(".")
	var parts: PackedStringArray = text.split("/")
	for part in parts:
		if part.is_empty() or part == "." or part == "..":
			return _fail("invalid_argument", "Invalid node path: " + text, "Use a path like Player/Sprite2D relative to the scene root.")
		if part.contains(String.chr(0)) or part.contains(":") or part.contains("@"):
			return _fail("invalid_argument", "Invalid node path: " + text)
	return _ok(text)


func _lookup_node(raw: Variant) -> Dictionary:
	var validated: Dictionary = _validate_node_path(raw)
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", "."))
	if _root == null:
		return _fail("invalid_argument", "No scene is open", "Call create_scene or open_scene first.")
	var node: Node = _root
	if path != ".":
		node = _root.get_node_or_null(NodePath(path))
	if node == null:
		return _fail("not_found", "Node not found: " + path, "Use get_scene_tree to inspect node paths.")
	return _ok({"node": node, "path": path})


func _instantiate_type(type_name: String) -> Dictionary:
	if type_name.is_empty():
		return _fail("invalid_argument", "Node type must not be empty")
	if not ClassDB.class_exists(type_name) or not ClassDB.can_instantiate(type_name):
		return _fail("invalid_argument", "Unknown or non-instantiable node type: " + type_name, "Use a built-in Godot Node class.")
	if not ClassDB.is_parent_class(type_name, "Node"):
		return _fail("invalid_argument", "Type is not a Node: " + type_name)
	var instance: Variant = ClassDB.instantiate(type_name)
	var node: Node = instance as Node
	if node == null:
		return _fail("godot_error", "Failed to instantiate node type: " + type_name)
	return _ok(node)


func _instantiate_resource(type_name: String) -> Dictionary:
	if type_name.is_empty():
		return _fail("invalid_argument", "Resource type must not be empty")
	if not ClassDB.class_exists(type_name) or not ClassDB.can_instantiate(type_name):
		return _fail("invalid_argument", "Unknown or non-instantiable resource type: " + type_name, "Use a built-in Godot Resource class.")
	if not ClassDB.is_parent_class(type_name, "Resource"):
		return _fail("invalid_argument", "Type is not a Resource: " + type_name)
	var instance: Variant = ClassDB.instantiate(type_name)
	var resource: Resource = instance as Resource
	if resource == null:
		return _fail("godot_error", "Failed to instantiate resource type: " + type_name)
	return _ok(resource)


func _ensure_owner_recursive(node: Node, owner: Node) -> void:
	for child in node.get_children():
		var child_node: Node = child
		if child_node != owner:
			child_node.owner = owner
		_ensure_owner_recursive(child_node, owner)


func _clear_scene() -> void:
	if _root != null:
		_root.free()
		_root = null
	_scene_path = ""
	_inherited_base_path = ""
	_scene_disk_hash = ""
	_dirty = false
	_clear_recovery()

func _file_hash(path: String) -> String:
	if path.is_empty() or not FileAccess.file_exists(path):
		return ""
	return FileAccess.get_sha256(path)


func _clear_recovery() -> void:
	for path in [RECOVERY_SCENE, RECOVERY_META]:
		if FileAccess.file_exists(path):
			DirAccess.remove_absolute(ProjectSettings.globalize_path(path))


func _write_recovery() -> void:
	if _root == null:
		_clear_recovery()
		return
	var absolute_dir: String = ProjectSettings.globalize_path(RECOVERY_DIR)
	if not DirAccess.dir_exists_absolute(absolute_dir):
		DirAccess.make_dir_recursive_absolute(absolute_dir)
	_ensure_owner_recursive(_root, _root)
	var packed: PackedScene = PackedScene.new()
	var pack_error: int = packed.pack(_root)
	if pack_error != OK:
		printerr("gdmcp daemon: recovery pack failed: ", error_string(pack_error))
		return
	var save_error: int = ResourceSaver.save(packed, RECOVERY_SCENE)
	if save_error != OK:
		printerr("gdmcp daemon: recovery save failed: ", error_string(save_error))
		return
	var file: FileAccess = FileAccess.open(RECOVERY_META, FileAccess.WRITE)
	if file == null:
		printerr("gdmcp daemon: recovery metadata open failed")
		return
	file.store_string(JSON.stringify({
		"scene_path": _scene_path,
		"dirty": _dirty,
		"inherited_base_path": _inherited_base_path,
	}))
	file.close()


func _restore_recovery() -> void:
	if not FileAccess.file_exists(RECOVERY_SCENE) or not FileAccess.file_exists(RECOVERY_META):
		_clear_recovery()
		return
	var meta_file: FileAccess = FileAccess.open(RECOVERY_META, FileAccess.READ)
	if meta_file == null:
		_clear_recovery()
		return
	var meta_text: String = meta_file.get_as_text()
	meta_file.close()
	var meta: Variant = JSON.parse_string(meta_text)
	if typeof(meta) != TYPE_DICTIONARY:
		_clear_recovery()
		return
	var meta_dict: Dictionary = meta
	var validated: Dictionary = _validate_res_path(meta_dict.get("scene_path", ""), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		_clear_recovery()
		return
	var resource: Resource = ResourceLoader.load(RECOVERY_SCENE) as Resource
	if resource == null or not (resource is PackedScene):
		printerr("gdmcp daemon: recovery scene unreadable")
		_clear_recovery()
		return
	var packed: PackedScene = resource
	var instance: Node = packed.instantiate()
	if instance == null:
		_clear_recovery()
		return
	_ensure_owner_recursive(instance, instance)
	if _root != null:
		_root.free()
	_root = instance
	_scene_path = str(validated.get("result", ""))
	var inherited_raw: Variant = meta_dict.get("inherited_base_path", "")
	if typeof(inherited_raw) == TYPE_STRING:
		_inherited_base_path = str(inherited_raw)
	else:
		_inherited_base_path = ""
	_scene_disk_hash = _file_hash(_scene_path)
	_dirty = bool(meta_dict.get("dirty", true))
	print("gdmcp daemon: restored recovery for ", _scene_path)


func _ensure_directory_for_res_path(path: String) -> void:
	var base: String = path.get_base_dir()
	if base.is_empty() or base == "res://":
		return
	var absolute: String = ProjectSettings.globalize_path(base)
	if not DirAccess.dir_exists_absolute(absolute):
		DirAccess.make_dir_recursive_absolute(absolute)


func _handle_get_scene_tree(params: Dictionary) -> Dictionary:
	var check: Dictionary = _require_scene()
	if not check.get("ok", false):
		return check
	var include_properties: bool = bool(params.get("include_properties", true))
	var start_node: Node = _root
	var start_path: String = "."
	var node_path_raw: Variant = params.get("node_path", null)
	if node_path_raw != null:
		var lookup: Dictionary = _lookup_node(node_path_raw)
		if not lookup.get("ok", false):
			return lookup
		var info: Dictionary = lookup.get("result", {})
		start_node = info.get("node", null) as Node
		start_path = str(info.get("path", "."))
	var prop_filter: Array[String] = []
	var props_raw: Variant = params.get("properties", null)
	if typeof(props_raw) == TYPE_ARRAY:
		for item in props_raw:
			if typeof(item) == TYPE_STRING and not str(item).is_empty():
				prop_filter.append(str(item))
	var tree: Dictionary = _node_tree(start_node, start_path, include_properties, prop_filter)
	return _ok({
		"scene_path": _scene_path,
		"dirty": _dirty,
		"root": tree,
	})


func _handle_get_class_info(params: Dictionary) -> Dictionary:
	var class_raw: Variant = params.get("class_name", null)
	if typeof(class_raw) != TYPE_STRING or str(class_raw).is_empty() or str(class_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "class_name must be a non-empty string")
	var class_text: String = str(class_raw)
	if not ClassDB.class_exists(class_text):
		return _fail("not_found", "Unknown Godot class: " + class_text, "Use a built-in ClassDB class name like Node2D or Sprite2D.")
	var instantiable: bool = ClassDB.can_instantiate(class_text)
	var is_node_class: bool = class_text == "Node" or ClassDB.is_parent_class(class_text, "Node")
	var is_resource_class: bool = class_text == "Resource" or ClassDB.is_parent_class(class_text, "Resource")
	var default_object: Object = null
	if instantiable and (is_node_class or is_resource_class):
		var created: Variant = ClassDB.instantiate(class_text)
		if created is Object:
			default_object = created as Object
	var properties: Array = []
	for prop in ClassDB.class_get_property_list(class_text):
		var prop_name: String = str(prop.get("name", ""))
		if prop_name.is_empty() or INTERNAL_PROPERTIES.has(prop_name) or prop_name.begins_with("_"):
			continue
		var usage: int = int(prop.get("usage", 0))
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		var entry: Dictionary = {
			"name": prop_name,
			"type": type_string(int(prop.get("type", TYPE_NIL))),
			"hint_string": str(prop.get("hint_string", "")),
			"usage": usage,
			"default": null,
		}
		if default_object != null:
			entry["default"] = _serialize_value(default_object.get(prop_name))
		properties.append(entry)
	if default_object != null and default_object is Node:
		var default_node: Node = default_object as Node
		default_node.free()
	var parent_raw: Variant = ClassDB.get_parent_class(class_text)
	var parent_name: Variant = null
	if typeof(parent_raw) == TYPE_STRING_NAME:
		var parent_text: String = str(parent_raw)
		if not parent_text.is_empty():
			parent_name = parent_text
	elif typeof(parent_raw) == TYPE_STRING and not str(parent_raw).is_empty():
		parent_name = str(parent_raw)
	return _ok({
		"class_name": class_text,
		"parent": parent_name,
		"instantiable": instantiable,
		"is_node": is_node_class,
		"is_resource": is_resource_class,
		"properties": properties,
	})


func _handle_get_resource(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Resource not found: " + path, "Check the path and try again.")
	var loaded: Resource = ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_IGNORE) as Resource
	if loaded == null:
		return _fail("godot_error", "Failed to load resource: " + path)
	var prop_filter: Array[String] = []
	var props_raw: Variant = params.get("properties", null)
	if typeof(props_raw) == TYPE_ARRAY:
		for item in props_raw:
			if typeof(item) == TYPE_STRING and not str(item).is_empty():
				prop_filter.append(str(item))
	return _ok({
		"path": path,
		"resource_type": loaded.get_class(),
		"properties": _object_properties(loaded, 0, prop_filter),
	})


func _node_groups(node: Node) -> Array:
	var groups: Array = []
	for group in node.get_groups():
		var group_name: String = str(group)
		if not group_name.begins_with("_"):
			groups.append(group_name)
	return groups


func _node_tree(node: Node, path: String, include_properties: bool, prop_filter: Array[String] = []) -> Dictionary:
	var data: Dictionary = {
		"name": str(node.name),
		"type": node.get_class(),
		"path": path,
		"script": _script_path(node),
		"groups": _node_groups(node),
		"children": [],
	}
	if include_properties:
		data["properties"] = _node_properties(node, prop_filter)
	var children: Array = []
	for child in node.get_children():
		var child_node: Node = child
		var child_path: String = str(child_node.name) if path == "." else path + "/" + str(child_node.name)
		children.append(_node_tree(child_node, child_path, include_properties, prop_filter))
	data["children"] = children
	return data


func _script_path(node: Node) -> Variant:
	var script: Script = node.get_script() as Script
	if script == null or script.resource_path.is_empty():
		return null
	return script.resource_path


func _node_properties(node: Node, prop_filter: Array[String] = []) -> Dictionary:
	return _object_properties(node, 0, prop_filter)


func _object_properties(source: Object, depth: int, prop_filter: Array[String] = []) -> Dictionary:
	var result: Dictionary = {}
	for prop in source.get_property_list():
		var prop_name: String = str(prop.get("name", ""))
		if prop_name.is_empty() or INTERNAL_PROPERTIES.has(prop_name) or prop_name.begins_with("_"):
			continue
		if not prop_filter.is_empty() and not prop_filter.has(prop_name):
			continue
		var usage: int = int(prop.get("usage", 0))
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		var explicitly_requested: bool = not prop_filter.is_empty() and prop_filter.has(prop_name)
		if (usage & PROPERTY_USAGE_SCRIPT_VARIABLE) == 0 and (usage & PROPERTY_USAGE_STORAGE) == 0 and not explicitly_requested:
			continue
		result[prop_name] = _serialize_value(source.get(prop_name), depth)
	return result


func _array_element_type(array: Array) -> String:
	if not array.is_typed():
		return ""
	var builtin: int = array.get_typed_builtin()
	if builtin != TYPE_NIL and builtin != TYPE_OBJECT:
		return type_string(builtin)
	var class_name_value: StringName = array.get_typed_class_name()
	if not str(class_name_value).is_empty():
		return str(class_name_value)
	var script: Variant = array.get_typed_script()
	if script != null and script is Script:
		var script_resource: Script = script
		if not script_resource.resource_path.is_empty():
			return script_resource.resource_path
	return "Object" if builtin == TYPE_OBJECT else ""


func _serialize_value(value: Variant, depth: int = 0) -> Variant:
	if depth > 8:
		return str(value)
	match typeof(value):
		TYPE_NIL, TYPE_BOOL, TYPE_INT, TYPE_FLOAT, TYPE_STRING:
			return value
		TYPE_VECTOR2:
			var v2: Vector2 = value
			return {"type": "Vector2", "value": [v2.x, v2.y]}
		TYPE_VECTOR2I:
			var v2i: Vector2i = value
			return {"type": "Vector2i", "value": [v2i.x, v2i.y]}
		TYPE_VECTOR3:
			var v3: Vector3 = value
			return {"type": "Vector3", "value": [v3.x, v3.y, v3.z]}
		TYPE_VECTOR3I:
			var v3i: Vector3i = value
			return {"type": "Vector3i", "value": [v3i.x, v3i.y, v3i.z]}
		TYPE_VECTOR4:
			var v4: Vector4 = value
			return {"type": "Vector4", "value": [v4.x, v4.y, v4.z, v4.w]}
		TYPE_VECTOR4I:
			var v4i: Vector4i = value
			return {"type": "Vector4i", "value": [v4i.x, v4i.y, v4i.z, v4i.w]}
		TYPE_RECT2:
			var rect: Rect2 = value
			return {"type": "Rect2", "value": [rect.position.x, rect.position.y, rect.size.x, rect.size.y]}
		TYPE_RECT2I:
			var rect_i: Rect2i = value
			return {"type": "Rect2i", "value": [rect_i.position.x, rect_i.position.y, rect_i.size.x, rect_i.size.y]}
		TYPE_TRANSFORM2D:
			var t2: Transform2D = value
			return {"type": "Transform2D", "value": [t2.x.x, t2.x.y, t2.y.x, t2.y.y, t2.origin.x, t2.origin.y]}
		TYPE_TRANSFORM3D:
			var t3: Transform3D = value
			return {
				"type": "Transform3D",
				"value": [
					t3.basis.x.x, t3.basis.x.y, t3.basis.x.z,
					t3.basis.y.x, t3.basis.y.y, t3.basis.y.z,
					t3.basis.z.x, t3.basis.z.y, t3.basis.z.z,
					t3.origin.x, t3.origin.y, t3.origin.z,
				],
			}
		TYPE_BASIS:
			var basis: Basis = value
			return {
				"type": "Basis",
				"value": [
					basis.x.x, basis.x.y, basis.x.z,
					basis.y.x, basis.y.y, basis.y.z,
					basis.z.x, basis.z.y, basis.z.z,
				],
			}
		TYPE_QUATERNION:
			var quat: Quaternion = value
			return {"type": "Quaternion", "value": [quat.x, quat.y, quat.z, quat.w]}
		TYPE_PLANE:
			var plane: Plane = value
			return {"type": "Plane", "value": [plane.normal.x, plane.normal.y, plane.normal.z, plane.d]}
		TYPE_AABB:
			var box: AABB = value
			return {
				"type": "AABB",
				"value": [box.position.x, box.position.y, box.position.z, box.size.x, box.size.y, box.size.z],
			}
		TYPE_PROJECTION:
			var projection: Projection = value
			return {
				"type": "Projection",
				"value": [
					projection.x.x, projection.x.y, projection.x.z, projection.x.w,
					projection.y.x, projection.y.y, projection.y.z, projection.y.w,
					projection.z.x, projection.z.y, projection.z.z, projection.z.w,
					projection.w.x, projection.w.y, projection.w.z, projection.w.w,
				],
			}
		TYPE_COLOR:
			var color: Color = value
			return {"type": "Color", "value": [color.r, color.g, color.b, color.a]}
		TYPE_NODE_PATH:
			return {"type": "NodePath", "value": str(value)}
		TYPE_STRING_NAME:
			return {"type": "StringName", "value": str(value)}
		TYPE_ARRAY:
			var items: Array = []
			for item in value:
				items.append(_serialize_value(item, depth + 1))
			var array_result: Dictionary = {"type": "Array", "value": items}
			var element_type: String = _array_element_type(value)
			if not element_type.is_empty():
				array_result["element_type"] = element_type
			return array_result
		TYPE_DICTIONARY:
			var mapping: Dictionary = {}
			var source: Dictionary = value
			for key in source.keys():
				mapping[str(key)] = _serialize_value(source[key], depth + 1)
			return {"type": "Dictionary", "value": mapping}
		TYPE_PACKED_BYTE_ARRAY:
			var bytes: PackedByteArray = value
			var byte_items: Array = []
			for item in bytes:
				byte_items.append(int(item))
			return {"type": "PackedByteArray", "value": byte_items}
		TYPE_PACKED_INT32_ARRAY:
			var int32s: PackedInt32Array = value
			var int32_items: Array = []
			for item in int32s:
				int32_items.append(int(item))
			return {"type": "PackedInt32Array", "value": int32_items}
		TYPE_PACKED_INT64_ARRAY:
			var int64s: PackedInt64Array = value
			var int64_items: Array = []
			for item in int64s:
				int64_items.append(int(item))
			return {"type": "PackedInt64Array", "value": int64_items}
		TYPE_PACKED_FLOAT32_ARRAY:
			var float32s: PackedFloat32Array = value
			var float32_items: Array = []
			for item in float32s:
				float32_items.append(float(item))
			return {"type": "PackedFloat32Array", "value": float32_items}
		TYPE_PACKED_FLOAT64_ARRAY:
			var float64s: PackedFloat64Array = value
			var float64_items: Array = []
			for item in float64s:
				float64_items.append(float(item))
			return {"type": "PackedFloat64Array", "value": float64_items}
		TYPE_PACKED_STRING_ARRAY:
			var strings: PackedStringArray = value
			var string_items: Array = []
			for item in strings:
				string_items.append(str(item))
			return {"type": "PackedStringArray", "value": string_items}
		TYPE_PACKED_VECTOR2_ARRAY:
			var vec2s: PackedVector2Array = value
			var vec2_items: Array = []
			for item in vec2s:
				vec2_items.append([item.x, item.y])
			return {"type": "PackedVector2Array", "value": vec2_items}
		TYPE_PACKED_VECTOR3_ARRAY:
			var vec3s: PackedVector3Array = value
			var vec3_items: Array = []
			for item in vec3s:
				vec3_items.append([item.x, item.y, item.z])
			return {"type": "PackedVector3Array", "value": vec3_items}
		TYPE_PACKED_VECTOR4_ARRAY:
			var vec4s: PackedVector4Array = value
			var vec4_items: Array = []
			for item in vec4s:
				vec4_items.append([item.x, item.y, item.z, item.w])
			return {"type": "PackedVector4Array", "value": vec4_items}
		TYPE_PACKED_COLOR_ARRAY:
			var colors: PackedColorArray = value
			var color_items: Array = []
			for item in colors:
				color_items.append([item.r, item.g, item.b, item.a])
			return {"type": "PackedColorArray", "value": color_items}
		TYPE_OBJECT:
			if value == null:
				return null
			var object: Object = value
			if object is Resource:
				var resource: Resource = object
				if not resource.resource_path.is_empty():
					return {"type": "Resource", "path": resource.resource_path}
				return {
					"type": "Resource",
					"resource_type": resource.get_class(),
					"properties": _object_properties(resource, depth + 1),
				}
			return str(value)
		_:
			return str(value)


func _decode_value(value: Variant) -> Dictionary:
	if typeof(value) == TYPE_DICTIONARY:
		var mapping: Dictionary = value
		if mapping.has("type") and typeof(mapping["type"]) == TYPE_STRING and TYPED_VALUE_NAMES.has(str(mapping["type"])):
			return _decode_typed(mapping)
		var out: Dictionary = {}
		for key in mapping.keys():
			if typeof(key) != TYPE_STRING:
				return _fail("invalid_argument", "Dictionary keys must be strings")
			var decoded: Dictionary = _decode_value(mapping[key])
			if not decoded.get("ok", false):
				return decoded
			out[key] = decoded.get("result", null)
		return _ok(out)
	if typeof(value) == TYPE_ARRAY:
		var source: Array = value
		var items: Array = []
		for item in source:
			var decoded_item: Dictionary = _decode_value(item)
			if not decoded_item.get("ok", false):
				return decoded_item
			items.append(decoded_item.get("result", null))
		return _ok(items)
	return _ok(value)


func _number_list(raw: Variant, size: int, type_name: String) -> Dictionary:
	if typeof(raw) != TYPE_ARRAY:
		return _fail("invalid_argument", type_name + " value must be a list")
	var items: Array = raw
	if items.size() != size:
		return _fail("invalid_argument", type_name + " needs exactly " + str(size) + " numbers")
	for item in items:
		if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
			return _fail("invalid_argument", type_name + " values must be numbers")
	return _ok(items)


func _raw_list(raw: Variant, type_name: String) -> Dictionary:
	if typeof(raw) != TYPE_ARRAY:
		return _fail("invalid_argument", type_name + " value must be a list")
	return _ok(raw)


func _color_value(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_ARRAY:
		return _fail("invalid_argument", "Color value must be a list")
	var raw_items: Array = raw
	if raw_items.size() != 3 and raw_items.size() != 4:
		return _fail("invalid_argument", "Color needs 3 or 4 numbers")
	for item in raw_items:
		if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
			return _fail("invalid_argument", "Color values must be numbers")
	var alpha: float = float(raw_items[3]) if raw_items.size() == 4 else 1.0
	return _ok(Color(float(raw_items[0]), float(raw_items[1]), float(raw_items[2]), alpha))


func _decode_typed(mapping: Dictionary) -> Dictionary:
	var type_name: String = str(mapping.get("type", ""))
	if type_name == "Vector2":
		var values: Dictionary = _number_list(mapping.get("value", null), 2, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector2(float(v[0]), float(v[1])))
	if type_name == "Vector2i":
		var values: Dictionary = _number_list(mapping.get("value", null), 2, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector2i(int(v[0]), int(v[1])))
	if type_name == "Vector3":
		var values: Dictionary = _number_list(mapping.get("value", null), 3, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector3(float(v[0]), float(v[1]), float(v[2])))
	if type_name == "Vector3i":
		var values: Dictionary = _number_list(mapping.get("value", null), 3, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector3i(int(v[0]), int(v[1]), int(v[2])))
	if type_name == "Vector4":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector4(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
	if type_name == "Vector4i":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Vector4i(int(v[0]), int(v[1]), int(v[2]), int(v[3])))
	if type_name == "Rect2":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Rect2(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
	if type_name == "Rect2i":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Rect2i(int(v[0]), int(v[1]), int(v[2]), int(v[3])))
	if type_name == "Transform2D":
		var values: Dictionary = _number_list(mapping.get("value", null), 6, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Transform2D(Vector2(float(v[0]), float(v[1])), Vector2(float(v[2]), float(v[3])), Vector2(float(v[4]), float(v[5]))))
	if type_name == "Basis":
		var values: Dictionary = _number_list(mapping.get("value", null), 9, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Basis(Vector3(float(v[0]), float(v[1]), float(v[2])), Vector3(float(v[3]), float(v[4]), float(v[5])), Vector3(float(v[6]), float(v[7]), float(v[8]))))
	if type_name == "Transform3D":
		var values: Dictionary = _number_list(mapping.get("value", null), 12, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		var basis: Basis = Basis(Vector3(float(v[0]), float(v[1]), float(v[2])), Vector3(float(v[3]), float(v[4]), float(v[5])), Vector3(float(v[6]), float(v[7]), float(v[8])))
		return _ok(Transform3D(basis, Vector3(float(v[9]), float(v[10]), float(v[11]))))
	if type_name == "Quaternion":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Quaternion(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
	if type_name == "Plane":
		var values: Dictionary = _number_list(mapping.get("value", null), 4, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Plane(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
	if type_name == "AABB":
		var values: Dictionary = _number_list(mapping.get("value", null), 6, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(AABB(Vector3(float(v[0]), float(v[1]), float(v[2])), Vector3(float(v[3]), float(v[4]), float(v[5]))))
	if type_name == "Projection":
		var values: Dictionary = _number_list(mapping.get("value", null), 16, type_name)
		if not values.get("ok", false):
			return values
		var v: Array = values.get("result", [])
		return _ok(Projection(
			Vector4(float(v[0]), float(v[1]), float(v[2]), float(v[3])),
			Vector4(float(v[4]), float(v[5]), float(v[6]), float(v[7])),
			Vector4(float(v[8]), float(v[9]), float(v[10]), float(v[11])),
			Vector4(float(v[12]), float(v[13]), float(v[14]), float(v[15])),
		))
	if type_name == "Color":
		return _color_value(mapping.get("value", null))
	if type_name == "NodePath":
		if typeof(mapping.get("value", null)) != TYPE_STRING:
			return _fail("invalid_argument", "NodePath value must be a string")
		return _ok(NodePath(str(mapping.get("value", ""))))
	if type_name == "StringName":
		if typeof(mapping.get("value", null)) != TYPE_STRING:
			return _fail("invalid_argument", "StringName value must be a string")
		return _ok(StringName(str(mapping.get("value", ""))))
	if type_name == "Array":
		var raw_array: Variant = mapping.get("value", null)
		if typeof(raw_array) != TYPE_ARRAY:
			return _fail("invalid_argument", "Array value must be a list")
		var array_items: Array = []
		for item in raw_array:
			var decoded_item: Dictionary = _decode_value(item)
			if not decoded_item.get("ok", false):
				return decoded_item
			array_items.append(decoded_item.get("result", null))
		return _ok(array_items)
	if type_name == "Dictionary":
		var raw_dict: Variant = mapping.get("value", null)
		if typeof(raw_dict) != TYPE_DICTIONARY:
			return _fail("invalid_argument", "Dictionary value must be an object")
		var source_dict: Dictionary = raw_dict
		var out_dict: Dictionary = {}
		for key in source_dict.keys():
			if typeof(key) != TYPE_STRING:
				return _fail("invalid_argument", "Dictionary keys must be strings")
			var decoded_value: Dictionary = _decode_value(source_dict[key])
			if not decoded_value.get("ok", false):
				return decoded_value
			out_dict[key] = decoded_value.get("result", null)
		return _ok(out_dict)
	if type_name == "PackedByteArray":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var byte_values: PackedByteArray = PackedByteArray()
		for item in source_values:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "PackedByteArray values must be integers")
			var byte_value: int = int(item)
			if byte_value < 0 or byte_value > 255:
				return _fail("invalid_argument", "PackedByteArray values must be between 0 and 255")
			byte_values.append(byte_value)
		return _ok(byte_values)
	if type_name == "PackedInt32Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var int32_values: PackedInt32Array = PackedInt32Array()
		for item in source_values:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "PackedInt32Array values must be integers")
			int32_values.append(int(item))
		return _ok(int32_values)
	if type_name == "PackedInt64Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var int64_values: PackedInt64Array = PackedInt64Array()
		for item in source_values:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "PackedInt64Array values must be integers")
			int64_values.append(int(item))
		return _ok(int64_values)
	if type_name == "PackedFloat32Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var float32_values: PackedFloat32Array = PackedFloat32Array()
		for item in source_values:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "PackedFloat32Array values must be numbers")
			float32_values.append(float(item))
		return _ok(float32_values)
	if type_name == "PackedFloat64Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var float64_values: PackedFloat64Array = PackedFloat64Array()
		for item in source_values:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "PackedFloat64Array values must be numbers")
			float64_values.append(float(item))
		return _ok(float64_values)
	if type_name == "PackedStringArray":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var string_values: PackedStringArray = PackedStringArray()
		for item in source_values:
			if typeof(item) != TYPE_STRING:
				return _fail("invalid_argument", "PackedStringArray values must be strings")
			string_values.append(str(item))
		return _ok(string_values)
	if type_name == "PackedVector2Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var vector2_values: PackedVector2Array = PackedVector2Array()
		for item in source_values:
			var components: Dictionary = _number_list(item, 2, type_name)
			if not components.get("ok", false):
				return components
			var v: Array = components.get("result", [])
			vector2_values.append(Vector2(float(v[0]), float(v[1])))
		return _ok(vector2_values)
	if type_name == "PackedVector3Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var vector3_values: PackedVector3Array = PackedVector3Array()
		for item in source_values:
			var components: Dictionary = _number_list(item, 3, type_name)
			if not components.get("ok", false):
				return components
			var v: Array = components.get("result", [])
			vector3_values.append(Vector3(float(v[0]), float(v[1]), float(v[2])))
		return _ok(vector3_values)
	if type_name == "PackedVector4Array":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var vector4_values: PackedVector4Array = PackedVector4Array()
		for item in source_values:
			var components: Dictionary = _number_list(item, 4, type_name)
			if not components.get("ok", false):
				return components
			var v: Array = components.get("result", [])
			vector4_values.append(Vector4(float(v[0]), float(v[1]), float(v[2]), float(v[3])))
		return _ok(vector4_values)
	if type_name == "PackedColorArray":
		var raw_values: Dictionary = _raw_list(mapping.get("value", null), type_name)
		if not raw_values.get("ok", false):
			return raw_values
		var source_values: Array = raw_values.get("result", [])
		var color_values: PackedColorArray = PackedColorArray()
		for item in source_values:
			var color_result: Dictionary = _color_value(item)
			if not color_result.get("ok", false):
				return color_result
			var color: Color = color_result.get("result", Color.WHITE)
			color_values.append(color)
		return _ok(color_values)
	if type_name == "Resource":
		if mapping.has("path"):
			var validated: Dictionary = _validate_res_path(mapping.get("path", null), RESOURCE_EXTENSIONS, "resource")
			if not validated.get("ok", false):
				return validated
			var resource_path: String = str(validated.get("result", ""))
			if not ResourceLoader.exists(resource_path):
				return _fail("not_found", "Resource not found: " + resource_path)
			var resource: Resource = load(resource_path) as Resource
			if resource == null:
				return _fail("godot_error", "Failed to load resource: " + resource_path)
			return _ok(resource)
		var raw_resource_type: Variant = mapping.get("resource_type", null)
		if typeof(raw_resource_type) != TYPE_STRING or str(raw_resource_type).is_empty():
			return _fail("invalid_argument", "Resource needs either 'path' or 'resource_type'", "Use a resource path or an inline resource_type with properties.")
		var instantiated: Dictionary = _instantiate_resource(str(raw_resource_type))
		if not instantiated.get("ok", false):
			return instantiated
		var inline_resource: Resource = instantiated.get("result", null) as Resource
		var raw_properties: Variant = mapping.get("properties", {})
		if raw_properties != null:
			if typeof(raw_properties) != TYPE_DICTIONARY:
				return _fail("invalid_argument", "Resource properties must be an object")
			var applied: Dictionary = _apply_properties(inline_resource, raw_properties, false)
			if not applied.get("ok", false):
				return applied
		return _ok(inline_resource)
	return _fail("invalid_argument", "Unsupported typed value: " + type_name)


func _find_property(node: Object, name: String) -> Dictionary:
	for prop in node.get_property_list():
		if str(prop.get("name", "")) == name:
			return prop
	return {}


func _number_array(raw: Variant, size: int) -> Array:
	if typeof(raw) != TYPE_ARRAY:
		return []
	var items: Array = raw
	if items.size() != size:
		return []
	for item in items:
		if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
			return []
	return items


func _dict_numbers(raw: Variant, keys: Array) -> Array:
	if typeof(raw) != TYPE_DICTIONARY:
		return []
	var mapping: Dictionary = raw
	var items: Array = []
	for key in keys:
		if not mapping.has(key):
			return []
		var item: Variant = mapping[key]
		if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
			return []
		items.append(item)
	return items


func _color_from_value(raw: Variant) -> Dictionary:
	if typeof(raw) == TYPE_COLOR:
		return _ok(raw)
	if typeof(raw) == TYPE_STRING:
		var text: String = str(raw)
		var parsed: Color = Color.from_string(text, Color(-1.0, -1.0, -1.0, -1.0))
		if parsed.r < 0.0:
			return _fail("invalid_argument", "Invalid color string: " + text)
		return _ok(parsed)
	var items: Array = []
	if typeof(raw) == TYPE_ARRAY:
		items = _number_array(raw, 3)
		if items.is_empty():
			items = _number_array(raw, 4)
	elif typeof(raw) == TYPE_DICTIONARY:
		var mapping: Dictionary = raw
		if mapping.has("r") and mapping.has("g") and mapping.has("b"):
			var values: Array = [mapping["r"], mapping["g"], mapping["b"]]
			if mapping.has("a"):
				values.append(mapping["a"])
			for item in values:
				if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
					return _fail("invalid_argument", "Color components must be numbers")
			items = values
	if items.is_empty():
		return _fail("invalid_argument", "Color value must be [r,g,b,a], {r,g,b,a}, or a hex string")
	var alpha: float = float(items[3]) if items.size() == 4 else 1.0
	return _ok(Color(float(items[0]), float(items[1]), float(items[2]), alpha))


func _coerce_for_property(prop_type: int, value: Variant) -> Dictionary:
	if prop_type == TYPE_INT and typeof(value) == TYPE_FLOAT:
		return _ok(int(value))
	if prop_type == TYPE_FLOAT and typeof(value) == TYPE_INT:
		return _ok(float(value))
	if prop_type == TYPE_COLOR:
		return _color_from_value(value)
	if prop_type == TYPE_VECTOR2 or prop_type == TYPE_VECTOR2I:
		var v2: Array = _number_array(value, 2)
		if v2.is_empty():
			v2 = _dict_numbers(value, ["x", "y"])
		if not v2.is_empty():
			if prop_type == TYPE_VECTOR2:
				return _ok(Vector2(float(v2[0]), float(v2[1])))
			return _ok(Vector2i(int(v2[0]), int(v2[1])))
	if prop_type == TYPE_VECTOR3 or prop_type == TYPE_VECTOR3I:
		var v3: Array = _number_array(value, 3)
		if v3.is_empty():
			v3 = _dict_numbers(value, ["x", "y", "z"])
		if not v3.is_empty():
			if prop_type == TYPE_VECTOR3:
				return _ok(Vector3(float(v3[0]), float(v3[1]), float(v3[2])))
			return _ok(Vector3i(int(v3[0]), int(v3[1]), int(v3[2])))
	if prop_type == TYPE_VECTOR4 or prop_type == TYPE_VECTOR4I:
		var v4: Array = _number_array(value, 4)
		if v4.is_empty():
			v4 = _dict_numbers(value, ["x", "y", "z", "w"])
		if not v4.is_empty():
			if prop_type == TYPE_VECTOR4:
				return _ok(Vector4(float(v4[0]), float(v4[1]), float(v4[2]), float(v4[3])))
			return _ok(Vector4i(int(v4[0]), int(v4[1]), int(v4[2]), int(v4[3])))
	if prop_type == TYPE_RECT2 or prop_type == TYPE_RECT2I:
		var rect: Array = _number_array(value, 4)
		if rect.is_empty():
			rect = _dict_numbers(value, ["x", "y", "width", "height"])
		if not rect.is_empty():
			if prop_type == TYPE_RECT2:
				return _ok(Rect2(float(rect[0]), float(rect[1]), float(rect[2]), float(rect[3])))
			return _ok(Rect2i(int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])))
	if prop_type == TYPE_NODE_PATH and typeof(value) == TYPE_STRING:
		return _ok(NodePath(str(value)))
	return _ok(value)


func _property_type_hint(prop_type: int) -> String:
	match prop_type:
		TYPE_COLOR:
			return 'Use [r,g,b,a], {"r":r,"g":g,"b":b,"a":a}, "#rrggbb", or {"type":"Color","value":[r,g,b,a]}.'
		TYPE_VECTOR2, TYPE_VECTOR2I:
			return 'Use [x,y], {"x":x,"y":y}, or {"type":"Vector2","value":[x,y]}.'
		TYPE_VECTOR3, TYPE_VECTOR3I:
			return 'Use [x,y,z], {"x":x,"y":y,"z":z}, or {"type":"Vector3","value":[x,y,z]}.'
		TYPE_VECTOR4, TYPE_VECTOR4I:
			return 'Use [x,y,z,w], {"x":x,"y":y,"z":z,"w":w}, or {"type":"Vector4","value":[x,y,z,w]}.'
		TYPE_RECT2, TYPE_RECT2I:
			return 'Use [x,y,width,height], {"x":x,"y":y,"width":w,"height":h}, or {"type":"Rect2","value":[x,y,w,h]}.'
	return 'Use a plain JSON value matching the property type or a typed wrapper {"type":"Vector2","value":[x,y]}.'


func _types_compatible(expected: int, actual: int) -> bool:
	if expected == actual:
		return true
	if expected == TYPE_STRING and actual == TYPE_STRING_NAME:
		return true
	if expected == TYPE_STRING_NAME and actual == TYPE_STRING:
		return true
	return false


func _apply_properties(target: Object, properties: Dictionary, disallow_name: bool = false) -> Dictionary:
	for key in properties.keys():
		if typeof(key) != TYPE_STRING or str(key).is_empty():
			return _fail("invalid_argument", "Property names must be non-empty strings")
		var prop_name: String = key
		if disallow_name and prop_name == "name":
			return _fail("invalid_argument", "Property 'name' cannot be set directly", "Set the name when adding a node.")
		var info: Dictionary = _find_property(target, prop_name)
		if info.is_empty():
			return _fail("invalid_argument", "Unknown property: " + prop_name, "Use get_scene_tree to inspect property names.")
		var decoded: Dictionary = _decode_value(properties[key])
		if not decoded.get("ok", false):
			return decoded
		var prop_type: int = int(info.get("type", TYPE_NIL))
		var coerced: Dictionary = _coerce_for_property(prop_type, decoded.get("result", null))
		if not coerced.get("ok", false):
			return _fail(
				"invalid_argument",
				"Failed to set property: " + prop_name + " (expected " + type_string(prop_type) + "): " + str(coerced.get("error", {}).get("message", "invalid value")),
				_property_type_hint(prop_type)
			)
		var value: Variant = coerced.get("result", null)
		if prop_type == TYPE_ARRAY and typeof(value) == TYPE_ARRAY:
			var current_raw: Variant = target.get(prop_name)
			if typeof(current_raw) == TYPE_ARRAY:
				var current_array: Array = current_raw
				if current_array.is_typed():
					var typed_array: Array = current_array.duplicate()
					var source_array: Array = value
					typed_array.assign(source_array)
					if typed_array.size() != source_array.size() or typed_array != source_array:
						return _fail("invalid_argument", "Failed to set property: " + prop_name, "Check the array element type and value.")
					value = typed_array
		target.set(prop_name, value)
		var current: Variant = target.get(prop_name)
		if not _types_compatible(typeof(value), typeof(current)):
			return _fail(
				"invalid_argument",
				"Failed to set property: " + prop_name + " (expected " + type_string(prop_type) + ", got " + type_string(typeof(value)) + ")",
				_property_type_hint(prop_type)
			)
	return _ok({})


func _handle_create_scene(params: Dictionary) -> Dictionary:
	var guard: Dictionary = _dirty_guard(params)
	if not guard.get("ok", false):
		return guard
	var validated: Dictionary = _validate_res_path(params.get("path", null), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite: bool = bool(params.get("overwrite", false))
	if FileAccess.file_exists(path) and not overwrite:
		return _fail("invalid_argument", "Scene already exists: " + path, "Use open_scene or pass overwrite=true.")
	var root_type: String = str(params.get("root_type", "Node"))
	var instantiated: Dictionary = _instantiate_type(root_type)
	if not instantiated.get("ok", false):
		return instantiated
	var root: Node = instantiated.get("result", null) as Node
	var root_name_raw: Variant = params.get("root_name", null)
	if root_name_raw == null or str(root_name_raw).is_empty():
		root_name_raw = path.get_file().get_basename()
	var name_result: Dictionary = _validate_node_name(root_name_raw)
	if not name_result.get("ok", false):
		root.free()
		return name_result
	root.name = str(name_result.get("result", "Root"))
	var old_root: Node = _root
	var old_path: String = _scene_path
	var old_disk_hash: String = _scene_disk_hash
	var old_dirty: bool = _dirty
	_root = root
	_scene_path = path
	_scene_disk_hash = ""
	_dirty = true
	var saved: Dictionary = _save_current(true)
	if not saved.get("ok", false):
		_root = old_root
		_scene_path = old_path
		_scene_disk_hash = old_disk_hash
		_dirty = old_dirty
		root.free()
		return saved
	return _ok({
		"scene_path": _scene_path,
		"root_name": str(_root.name),
		"root_type": root_type,
		"saved": true,
		"dirty": _dirty,
	})


func _handle_open_scene(params: Dictionary) -> Dictionary:
	var guard: Dictionary = _dirty_guard(params)
	if not guard.get("ok", false):
		return guard
	var validated: Dictionary = _validate_res_path(params.get("path", null), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	return _open_scene_path(path)


func _open_scene_path(path: String) -> Dictionary:
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Scene not found: " + path)
	var resource: Resource = ResourceLoader.load(path) as Resource
	if resource == null or not (resource is PackedScene):
		return _fail("godot_error", "Failed to load scene: " + path)
	var packed: PackedScene = resource
	var instance: Node = packed.instantiate()
	if instance == null:
		return _fail("godot_error", "Failed to instantiate scene: " + path)
	_ensure_owner_recursive(instance, instance)
	_clear_scene()
	_root = instance
	_scene_path = path
	_inherited_base_path = _detect_inherited_base(path)
	_scene_disk_hash = _file_hash(path)
	_dirty = false
	_write_recovery()
	return _ok({"scene_path": _scene_path, "dirty": _dirty})


func _handle_reload_scene(params: Dictionary) -> Dictionary:
	var check: Dictionary = _require_scene()
	if not check.get("ok", false):
		return check
	if _scene_path.is_empty():
		return _fail("invalid_argument", "Current scene has no saved path", "Use save_scene_as first.")
	var guard: Dictionary = _dirty_guard(params)
	if not guard.get("ok", false):
		return guard
	return _open_scene_path(_scene_path)


func _handle_add_node(params: Dictionary) -> Dictionary:
	var check: Dictionary = _require_scene()
	if not check.get("ok", false):
		return check
	var raw_nodes: Variant = params.get("nodes", null)
	if typeof(raw_nodes) != TYPE_ARRAY:
		return _fail("invalid_argument", "nodes must be a list")
	var nodes: Array = raw_nodes
	if nodes.is_empty():
		return _fail("invalid_argument", "nodes must not be empty")
	var added: Array[Node] = []
	for item in nodes:
		if typeof(item) != TYPE_DICTIONARY:
			_rollback_added(added)
			return _fail("invalid_argument", "Each node spec must be an object")
		var spec: Dictionary = item
		var parent_raw: Variant = spec.get("parent", ".")
		var parent_lookup: Dictionary = _lookup_node(parent_raw)
		if not parent_lookup.get("ok", false):
			_rollback_added(added)
			return parent_lookup
		var parent_info: Dictionary = parent_lookup.get("result", {})
		var parent: Node = parent_info.get("node", null) as Node
		var name_result: Dictionary = _validate_node_name(spec.get("name", null))
		if not name_result.get("ok", false):
			_rollback_added(added)
			return name_result
		var node_name: String = str(name_result.get("result", ""))
		for existing in parent.get_children():
			if str(existing.name) == node_name:
				_rollback_added(added)
				return _fail("invalid_argument", "Node already exists: " + node_name, "Choose a different node name.")
		var type_name: String = str(spec.get("type", "Node"))
		var instantiated: Dictionary = _instantiate_type(type_name)
		if not instantiated.get("ok", false):
			_rollback_added(added)
			return instantiated
		var node: Node = instantiated.get("result", null) as Node
		node.name = node_name
		parent.add_child(node)
		node.owner = _root
		added.append(node)
		var props_raw: Variant = spec.get("properties", {})
		if props_raw != null:
			if typeof(props_raw) != TYPE_DICTIONARY:
				_rollback_added(added)
				return _fail("invalid_argument", "properties must be an object")
			var props: Dictionary = props_raw
			var applied: Dictionary = _apply_properties(node, props, true)
			if not applied.get("ok", false):
				_rollback_added(added)
				return applied
	_dirty = true
	_write_recovery()
	var paths: Array = []
	for node in added:
		paths.append(_node_path(node))
	return _ok({"nodes": paths, "dirty": _dirty})


func _rollback_added(added: Array[Node]) -> void:
	for index in range(added.size() - 1, -1, -1):
		var node: Node = added[index]
		if is_instance_valid(node):
			if node.get_parent() != null:
				node.get_parent().remove_child(node)
			node.free()


func _node_path(node: Node) -> String:
	var parts: Array[String] = []
	var current: Node = node
	while current != null and current != _root:
		parts.push_front(str(current.name))
		current = current.get_parent()
	if current != _root:
		return ""
	return "." if parts.is_empty() else "/".join(parts)


func _handle_set_node_property(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var node_path: String = str(info.get("path", "."))
	var prop_name: Variant = params.get("name", null)
	if typeof(prop_name) != TYPE_STRING or str(prop_name).is_empty():
		return _fail("invalid_argument", "Property name must be a non-empty string")
	var properties: Dictionary = {}
	properties[str(prop_name)] = params.get("value", null)
	var applied: Dictionary = _apply_properties(node, properties, true)
	if not applied.get("ok", false):
		return applied
	_dirty = true
	_write_recovery()
	return _ok({
		"node_path": node_path,
		"name": str(prop_name),
		"value": _serialize_value(node.get(str(prop_name))),
		"dirty": _dirty,
	})


func _handle_remove_node(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var node_path: String = str(info.get("path", "."))
	if node_path == "." or node == _root:
		return _fail("invalid_argument", "Cannot remove the scene root")
	var parent: Node = node.get_parent()
	if parent == null:
		return _fail("godot_error", "Node has no parent")
	parent.remove_child(node)
	node.free()
	_dirty = true
	_write_recovery()
	return _ok({"removed": node_path, "dirty": _dirty})


func _handle_attach_script(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var node_path: String = str(info.get("path", "."))
	var script_exts: Array[String] = ["gd"]
	var validated: Dictionary = _validate_res_path(params.get("script_path", null), script_exts, "script")
	if not validated.get("ok", false):
		return validated
	var script_path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(script_path):
		return _fail("not_found", "Script not found: " + script_path)
	var script_resource: Resource = ResourceLoader.load(script_path, "", ResourceLoader.CACHE_MODE_REPLACE) as Resource
	if script_resource == null or not (script_resource is GDScript):
		return _fail("godot_error", "Failed to load GDScript: " + script_path)
	var script: GDScript = script_resource
	if not script.can_instantiate():
		return _fail("invalid_argument", "Script is not valid or cannot be instantiated: " + script_path, "Fix the script errors before attaching it.")
	node.set_script(script)
	if node.get_script() != script:
		return _fail("invalid_argument", "Script is not compatible with node: " + node_path, "Check the script's extends base class.")
	_dirty = true
	_write_recovery()
	return _ok({"node_path": node_path, "script_path": script_path, "dirty": _dirty})


func _snapshot_value(value: Variant) -> Variant:
	if typeof(value) == TYPE_ARRAY:
		var array_value: Array = value
		return array_value.duplicate(true)
	if typeof(value) == TYPE_DICTIONARY:
		var dict_value: Dictionary = value
		return dict_value.duplicate(true)
	return value


func _handle_set_node_properties(params: Dictionary) -> Dictionary:
	var raw_updates: Variant = params.get("updates", null)
	if typeof(raw_updates) != TYPE_ARRAY:
		return _fail("invalid_argument", "updates must be a list")
	var updates: Array = raw_updates
	if updates.is_empty():
		return _fail("invalid_argument", "updates must not be empty")
	var snapshots: Array = []
	var results: Array = []
	for item in updates:
		if typeof(item) != TYPE_DICTIONARY:
			_restore_snapshots(snapshots)
			return _fail("invalid_argument", "Each update must be an object")
		var update: Dictionary = item
		var lookup: Dictionary = _lookup_node(update.get("node_path", null))
		if not lookup.get("ok", false):
			_restore_snapshots(snapshots)
			return lookup
		var info: Dictionary = lookup.get("result", {})
		var node: Node = info.get("node", null) as Node
		var node_path: String = str(info.get("path", "."))
		var prop_raw: Variant = update.get("name", null)
		if typeof(prop_raw) != TYPE_STRING or str(prop_raw).is_empty():
			_restore_snapshots(snapshots)
			return _fail("invalid_argument", "Property name must be a non-empty string")
		var prop_name: String = str(prop_raw)
		if _find_property(node, prop_name).is_empty():
			_restore_snapshots(snapshots)
			return _fail("invalid_argument", "Unknown property: " + prop_name, "Use get_scene_tree to inspect property names.")
		snapshots.append({"node": node, "name": prop_name, "value": _snapshot_value(node.get(prop_name))})
		var properties: Dictionary = {}
		properties[prop_name] = update.get("value", null)
		var applied: Dictionary = _apply_properties(node, properties, true)
		if not applied.get("ok", false):
			_restore_snapshots(snapshots)
			return applied
		results.append({
			"node_path": node_path,
			"name": prop_name,
			"value": _serialize_value(node.get(prop_name)),
		})
	_dirty = true
	_write_recovery()
	return _ok({"updates": results, "dirty": _dirty})


func _restore_snapshots(snapshots: Array) -> void:
	for index in range(snapshots.size() - 1, -1, -1):
		var snapshot: Dictionary = snapshots[index]
		var node: Node = snapshot.get("node", null) as Node
		if node != null and is_instance_valid(node):
			node.set(str(snapshot.get("name", "")), snapshot.get("value"))


func _handle_rename_node(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var old_path: String = str(info.get("path", "."))
	var name_result: Dictionary = _validate_node_name(params.get("new_name", null))
	if not name_result.get("ok", false):
		return name_result
	var new_name: String = str(name_result.get("result", ""))
	if str(node.name) == new_name:
		return _ok({"old_path": old_path, "node_path": old_path, "name": new_name, "dirty": _dirty})
	var parent: Node = node.get_parent()
	if parent != null:
		for existing in parent.get_children():
			if existing != node and str(existing.name) == new_name:
				return _fail("invalid_argument", "Node already exists: " + new_name, "Choose a different node name.")
	node.name = new_name
	_dirty = true
	_write_recovery()
	return _ok({"old_path": old_path, "node_path": _node_path(node), "name": new_name, "dirty": _dirty})


func _handle_duplicate_node(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var source_path: String = str(info.get("path", "."))
	if node == _root:
		return _fail("invalid_argument", "Cannot duplicate the scene root")
	var target_parent: Node = node.get_parent()
	var parent_raw: Variant = params.get("parent", null)
	if parent_raw != null:
		var parent_lookup: Dictionary = _lookup_node(parent_raw)
		if not parent_lookup.get("ok", false):
			return parent_lookup
		var parent_info: Dictionary = parent_lookup.get("result", {})
		target_parent = parent_info.get("node", null) as Node
	if target_parent == null:
		return _fail("godot_error", "Node has no parent")
	var new_name_raw: Variant = params.get("new_name", null)
	var target_name: String = ""
	if new_name_raw == null:
		var base: String = str(node.name)
		var suffix: int = 2
		target_name = base + str(suffix)
		while target_parent.get_node_or_null(NodePath(target_name)) != null:
			suffix += 1
			target_name = base + str(suffix)
	else:
		var name_result: Dictionary = _validate_node_name(new_name_raw)
		if not name_result.get("ok", false):
			return name_result
		target_name = str(name_result.get("result", ""))
		if target_parent.get_node_or_null(NodePath(target_name)) != null:
			return _fail("invalid_argument", "Node already exists: " + target_name, "Choose a different node name.")
	var copy: Node = node.duplicate() as Node
	if copy == null:
		return _fail("godot_error", "Failed to duplicate node: " + source_path)
	copy.name = target_name
	target_parent.add_child(copy)
	copy.owner = _root
	_ensure_owner_recursive(copy, _root)
	_dirty = true
	_write_recovery()
	return _ok({"source": source_path, "node_path": _node_path(copy), "dirty": _dirty})


func _handle_reparent_node(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var old_path: String = str(info.get("path", "."))
	if node == _root:
		return _fail("invalid_argument", "Cannot reparent the scene root")
	var parent_lookup: Dictionary = _lookup_node(params.get("new_parent", null))
	if not parent_lookup.get("ok", false):
		return parent_lookup
	var parent_info: Dictionary = parent_lookup.get("result", {})
	var new_parent: Node = parent_info.get("node", null) as Node
	if new_parent == node or node.is_ancestor_of(new_parent):
		return _fail("invalid_argument", "Cannot reparent a node under itself or its descendants")
	var keep_global_raw: Variant = params.get("keep_global_transform", true)
	if typeof(keep_global_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "keep_global_transform must be a boolean")
	var new_name_raw: Variant = params.get("new_name", null)
	var target_name: String = str(node.name)
	if new_name_raw != null:
		var name_result: Dictionary = _validate_node_name(new_name_raw)
		if not name_result.get("ok", false):
			return name_result
		target_name = str(name_result.get("result", ""))
	for existing in new_parent.get_children():
		if existing != node and str(existing.name) == target_name:
			return _fail("invalid_argument", "Node already exists: " + target_name, "Choose a different node name.")
	node.reparent(new_parent, bool(keep_global_raw))
	if str(node.name) != target_name:
		node.name = target_name
	_dirty = true
	_write_recovery()
	return _ok({"old_path": old_path, "node_path": _node_path(node), "parent": _node_path(new_parent), "dirty": _dirty})


func _handle_instantiate_scene(params: Dictionary) -> Dictionary:
	var check: Dictionary = _require_scene()
	if not check.get("ok", false):
		return check
	var validated: Dictionary = _validate_res_path(params.get("scene_path", null), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	var scene_path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(scene_path):
		return _fail("not_found", "Scene not found: " + scene_path, "Check the scene path and try again.")
	var parent_lookup: Dictionary = _lookup_node(params.get("parent", "."))
	if not parent_lookup.get("ok", false):
		return parent_lookup
	var parent_info: Dictionary = parent_lookup.get("result", {})
	var parent: Node = parent_info.get("node", null) as Node
	var parent_path: String = str(parent_info.get("path", "."))
	var packed: PackedScene = ResourceLoader.load(scene_path) as PackedScene
	if packed == null:
		return _fail("godot_error", "Failed to load scene: " + scene_path)
	var instance: Node = packed.instantiate()
	if instance == null:
		return _fail("godot_error", "Failed to instantiate scene: " + scene_path)
	var name_raw: Variant = params.get("name", null)
	var target_name: String = ""
	if name_raw == null:
		var base_name: String = str(instance.name)
		target_name = base_name
		var suffix: int = 2
		while parent.get_node_or_null(NodePath(target_name)) != null:
			target_name = base_name + str(suffix)
			suffix += 1
	else:
		var name_result: Dictionary = _validate_node_name(name_raw)
		if not name_result.get("ok", false):
			instance.free()
			return name_result
		target_name = str(name_result.get("result", ""))
		if parent.get_node_or_null(NodePath(target_name)) != null:
			instance.free()
			return _fail("invalid_argument", "Node already exists: " + target_name, "Choose a different node name.")
	instance.name = target_name
	parent.add_child(instance)
	instance.owner = _root
	_ensure_owner_recursive(instance, instance)
	var props_raw: Variant = params.get("properties", {})
	if props_raw != null:
		if typeof(props_raw) != TYPE_DICTIONARY:
			parent.remove_child(instance)
			instance.free()
			return _fail("invalid_argument", "properties must be an object")
		var applied: Dictionary = _apply_properties(instance, props_raw, true)
		if not applied.get("ok", false):
			parent.remove_child(instance)
			instance.free()
			return applied
	_dirty = true
	_write_recovery()
	return _ok({
		"scene_path": scene_path,
		"node_path": _node_path(instance),
		"name": target_name,
		"parent": parent_path,
		"dirty": _dirty,
	})


func _handle_create_inherited_scene(params: Dictionary) -> Dictionary:
	var guard: Dictionary = _dirty_guard(params)
	if not guard.get("ok", false):
		return guard
	var tscn_only: Array[String] = ["tscn"]
	var validated: Dictionary = _validate_res_path(params.get("path", null), tscn_only, "scene")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite_raw: Variant = params.get("overwrite", false)
	if typeof(overwrite_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "overwrite must be a boolean")
	var overwrite: bool = bool(overwrite_raw)
	if FileAccess.file_exists(path) and not overwrite:
		return _fail("invalid_argument", "Scene already exists: " + path, "Use open_scene or pass overwrite=true.")
	var base_validated: Dictionary = _validate_res_path(params.get("base_path", null), SCENE_EXTENSIONS, "base scene")
	if not base_validated.get("ok", false):
		return base_validated
	var base_path: String = str(base_validated.get("result", ""))
	if not FileAccess.file_exists(base_path):
		return _fail("not_found", "Base scene not found: " + base_path)
	if base_path == path:
		return _fail("invalid_argument", "Inherited scene path must differ from base scene path")
	var base_resource: Resource = ResourceLoader.load(base_path) as Resource
	if base_resource == null or not (base_resource is PackedScene):
		return _fail("godot_error", "Failed to load base scene: " + base_path)
	var base_packed: PackedScene = base_resource
	var base_instance: Node = base_packed.instantiate()
	if base_instance == null:
		return _fail("godot_error", "Failed to instantiate base scene: " + base_path)
	var default_root_name: String = str(base_instance.name)
	base_instance.free()
	var root_name_raw: Variant = params.get("root_name", null)
	var root_name: String = default_root_name
	if root_name_raw != null:
		var name_result: Dictionary = _validate_node_name(root_name_raw)
		if not name_result.get("ok", false):
			return name_result
		root_name = str(name_result.get("result", ""))
	_ensure_directory_for_res_path(path)
	var absolute: String = ProjectSettings.globalize_path(path)
	var file: FileAccess = FileAccess.open(absolute, FileAccess.WRITE)
	if file == null:
		return _fail("godot_error", "Failed to write inherited scene: " + error_string(FileAccess.get_open_error()))
	file.store_string("[gd_scene load_steps=2 format=3]\n\n[ext_resource type=\"PackedScene\" path=\"%s\" id=\"1_base\"]\n\n[node name=\"%s\" instance=ExtResource(\"1_base\")]\n" % [base_path, root_name])
	file.close()
	var opened: Dictionary = _open_scene_path(path)
	if not opened.get("ok", false):
		DirAccess.remove_absolute(absolute)
		return opened
	return _ok({
		"scene_path": path,
		"base_path": base_path,
		"root_name": root_name,
		"saved": true,
		"dirty": _dirty,
	})


func _handle_add_node_group(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var node_path: String = str(info.get("path", "."))
	var group_raw: Variant = params.get("group", null)
	if typeof(group_raw) != TYPE_STRING or str(group_raw).is_empty() or str(group_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "group must be a non-empty string")
	var persistent_raw: Variant = params.get("persistent", true)
	if typeof(persistent_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "persistent must be a boolean")
	var group_name: String = str(group_raw)
	node.add_to_group(StringName(group_name), bool(persistent_raw))
	_dirty = true
	_write_recovery()
	return _ok({"node_path": node_path, "group": group_name, "groups": _node_groups(node), "dirty": _dirty})


func _handle_remove_node_group(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_node(params.get("node_path", null))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var node_path: String = str(info.get("path", "."))
	var group_raw: Variant = params.get("group", null)
	if typeof(group_raw) != TYPE_STRING or str(group_raw).is_empty() or str(group_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "group must be a non-empty string")
	var group_name: String = str(group_raw)
	var was_member: bool = node.is_in_group(StringName(group_name))
	if was_member:
		node.remove_from_group(StringName(group_name))
		_dirty = true
		_write_recovery()
	return _ok({"node_path": node_path, "group": group_name, "groups": _node_groups(node), "removed": was_member, "dirty": _dirty})


func _handle_connect_signal(params: Dictionary) -> Dictionary:
	var source_lookup: Dictionary = _lookup_node(params.get("source_path", null))
	if not source_lookup.get("ok", false):
		return source_lookup
	var source_info: Dictionary = source_lookup.get("result", {})
	var source: Node = source_info.get("node", null) as Node
	var source_path: String = str(source_info.get("path", "."))
	var signal_raw: Variant = params.get("signal_name", null)
	if typeof(signal_raw) != TYPE_STRING or str(signal_raw).is_empty() or str(signal_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "signal_name must be a non-empty string")
	var signal_name: String = str(signal_raw)
	if not source.has_signal(signal_name):
		return _fail("invalid_argument", "Unknown signal: " + signal_name, "Use a signal defined by the node or its script.")
	var target_lookup: Dictionary = _lookup_node(params.get("target_path", null))
	if not target_lookup.get("ok", false):
		return target_lookup
	var target_info: Dictionary = target_lookup.get("result", {})
	var target: Node = target_info.get("node", null) as Node
	var target_path: String = str(target_info.get("path", "."))
	var method_raw: Variant = params.get("method_name", null)
	if typeof(method_raw) != TYPE_STRING or str(method_raw).is_empty() or str(method_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "method_name must be a non-empty string")
	var method_name: String = str(method_raw)
	if not target.has_method(method_name):
		return _fail("invalid_argument", "Unknown method on target: " + method_name)
	var persistent_raw: Variant = params.get("persistent", true)
	if typeof(persistent_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "persistent must be a boolean")
	var deferred_raw: Variant = params.get("deferred", false)
	if typeof(deferred_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "deferred must be a boolean")
	var callable: Callable = Callable(target, method_name)
	var already: bool = source.is_connected(signal_name, callable)
	if not already:
		var flags: int = 0
		if bool(persistent_raw):
			flags |= CONNECT_PERSIST
		if bool(deferred_raw):
			flags |= CONNECT_DEFERRED
		var err: int = source.connect(signal_name, callable, flags)
		if err != OK:
			return _fail("godot_error", "Failed to connect signal: " + error_string(err))
		_dirty = true
		_write_recovery()
	return _ok({"source": source_path, "signal": signal_name, "target": target_path, "method": method_name, "connected": true, "dirty": _dirty})


func _handle_disconnect_signal(params: Dictionary) -> Dictionary:
	var source_lookup: Dictionary = _lookup_node(params.get("source_path", null))
	if not source_lookup.get("ok", false):
		return source_lookup
	var source_info: Dictionary = source_lookup.get("result", {})
	var source: Node = source_info.get("node", null) as Node
	var source_path: String = str(source_info.get("path", "."))
	var signal_raw: Variant = params.get("signal_name", null)
	if typeof(signal_raw) != TYPE_STRING or str(signal_raw).is_empty() or str(signal_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "signal_name must be a non-empty string")
	var signal_name: String = str(signal_raw)
	if not source.has_signal(signal_name):
		return _fail("invalid_argument", "Unknown signal: " + signal_name)
	var target_lookup: Dictionary = _lookup_node(params.get("target_path", null))
	if not target_lookup.get("ok", false):
		return target_lookup
	var target_info: Dictionary = target_lookup.get("result", {})
	var target: Node = target_info.get("node", null) as Node
	var target_path: String = str(target_info.get("path", "."))
	var method_raw: Variant = params.get("method_name", null)
	if typeof(method_raw) != TYPE_STRING or str(method_raw).is_empty():
		return _fail("invalid_argument", "method_name must be a non-empty string")
	var method_name: String = str(method_raw)
	var callable: Callable = Callable(target, method_name)
	var was_connected: bool = source.is_connected(signal_name, callable)
	if was_connected:
		source.disconnect(signal_name, callable)
		_dirty = true
		_write_recovery()
	return _ok({"source": source_path, "signal": signal_name, "target": target_path, "method": method_name, "disconnected": was_connected, "dirty": _dirty})


func _handle_invalidate_script(params: Dictionary) -> Dictionary:
	var script_exts: Array[String] = ["gd"]
	var validated: Dictionary = _validate_res_path(params.get("path", null), script_exts, "script")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _ok({"path": path, "invalidated": false})
	var loaded: Resource = ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_REPLACE) as Resource
	if loaded is GDScript:
		var script: GDScript = loaded
		return _ok({"path": path, "invalidated": script.can_instantiate()})
	return _ok({"path": path, "invalidated": loaded != null})


func _extract_quoted_attr(line: String, attr: String) -> String:
	var key: String = attr + "=\""
	var start: int = line.find(key)
	if start < 0:
		return ""
	start += key.length()
	var end: int = line.find("\"", start)
	if end < 0:
		return ""
	return line.substr(start, end - start)


func _detect_inherited_base(path: String) -> String:
	if not path.to_lower().ends_with(".tscn") or not FileAccess.file_exists(path):
		return ""
	var file: FileAccess = FileAccess.open(path, FileAccess.READ)
	if file == null:
		return ""
	var text: String = file.get_as_text()
	file.close()
	var ext_paths: Dictionary = {}
	var root_instance_id: String = ""
	for raw_line in text.split("\n"):
		var line: String = raw_line.strip_edges()
		if line.begins_with("[ext_resource ") and line.contains("type=\"PackedScene\""):
			var ext_path: String = _extract_quoted_attr(line, "path")
			var ext_id: String = _extract_quoted_attr(line, "id")
			if not ext_path.is_empty() and not ext_id.is_empty():
				ext_paths[ext_id] = ext_path
		elif line.begins_with("[node ") and root_instance_id.is_empty():
			var marker: String = "instance=ExtResource(\""
			var start: int = line.find(marker)
			if start >= 0:
				start += marker.length()
				var end: int = line.find("\"", start)
				if end > start:
					root_instance_id = line.substr(start, end - start)
	if root_instance_id.is_empty():
		return ""
	return str(ext_paths.get(root_instance_id, ""))


func _relative_tree_path(node: Node, scene_root: Node) -> String:
	var parts: Array[String] = []
	var current: Node = node
	while current != null and current != scene_root:
		parts.push_front(str(current.name))
		current = current.get_parent()
	if current != scene_root:
		return ""
	return "." if parts.is_empty() else "/".join(parts)


func _collect_node_map(node: Node, scene_root: Node, mapping: Dictionary) -> void:
	mapping[_relative_tree_path(node, scene_root)] = node
	for child in node.get_children():
		var child_node: Node = child
		_collect_node_map(child_node, scene_root, mapping)


func _ensure_ext_resource(path: String, type_name: String, ext_resources: Dictionary) -> String:
	if ext_resources.has(path):
		var existing: Dictionary = ext_resources[path]
		return str(existing.get("id", ""))
	var id: String = "1_base" if ext_resources.is_empty() else "%d_ext" % (ext_resources.size() + 1)
	ext_resources[path] = {"id": id, "type": type_name}
	return id


func _format_tscn_value(value: Variant, ext_resources: Dictionary) -> String:
	if value == null:
		return "null"
	if value is Resource:
		var resource: Resource = value as Resource
		if resource.resource_path.is_empty():
			return "null"
		var type_name: String = resource.get_class()
		if resource is Script:
			type_name = "Script"
		elif resource is PackedScene:
			type_name = "PackedScene"
		elif resource is Texture2D:
			type_name = "Texture2D"
		elif resource is AudioStream:
			type_name = "AudioStream"
		var id: String = _ensure_ext_resource(resource.resource_path, type_name, ext_resources)
		return "ExtResource(\"%s\")" % id
	return var_to_str(value)


func _emit_property_lines(node: Node, base_node: Node, ext_resources: Dictionary) -> Array[String]:
	var lines: Array[String] = []
	var current_script: Script = node.get_script() as Script
	var base_script: Script = null
	if base_node != null:
		base_script = base_node.get_script() as Script
	if current_script != base_script:
		if current_script == null:
			lines.append("script = null")
		elif not current_script.resource_path.is_empty():
			var script_id: String = _ensure_ext_resource(current_script.resource_path, "Script", ext_resources)
			lines.append("script = ExtResource(\"%s\")" % script_id)
	for prop in node.get_property_list():
		var prop_name: String = str(prop.get("name", ""))
		if prop_name.is_empty() or INTERNAL_PROPERTIES.has(prop_name) or prop_name.begins_with("_"):
			continue
		var usage: int = int(prop.get("usage", 0))
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		if (usage & PROPERTY_USAGE_SCRIPT_VARIABLE) == 0 and (usage & PROPERTY_USAGE_STORAGE) == 0:
			continue
		var current_value: Variant = node.get(prop_name)
		if base_node != null:
			var base_value: Variant = base_node.get(prop_name)
			if current_value == base_value:
				continue
		lines.append("%s = %s" % [prop_name, _format_tscn_value(current_value, ext_resources)])
	return lines


func _node_parent_path(path: String) -> String:
	var index: int = path.rfind("/")
	if index < 0:
		return "."
	return path.substr(0, index)


func _append_inherited_nodes(node: Node, base_map: Dictionary, ext_resources: Dictionary, body_nodes: Array[String]) -> void:
	for child in node.get_children():
		var child_node: Node = child
		var path: String = _relative_tree_path(child_node, _root)
		var parent_path: String = _node_parent_path(path)
		if base_map.has(path):
			var base_node: Node = base_map[path] as Node
			var prop_lines: Array[String] = _emit_property_lines(child_node, base_node, ext_resources)
			if not prop_lines.is_empty():
				var block: String = "[node name=\"%s\" parent=\"%s\"]" % [str(child_node.name), parent_path]
				for line in prop_lines:
					block += "\n" + line
				body_nodes.append(block)
		else:
			var inst_path: String = child_node.scene_file_path
			var block: String = ""
			if not inst_path.is_empty() and inst_path != _scene_path:
				var inst_id: String = _ensure_ext_resource(inst_path, "PackedScene", ext_resources)
				block = "[node name=\"%s\" parent=\"%s\" instance=ExtResource(\"%s\")]" % [str(child_node.name), parent_path, inst_id]
			else:
				block = "[node name=\"%s\" type=\"%s\" parent=\"%s\"]" % [str(child_node.name), child_node.get_class(), parent_path]
			var prop_lines: Array[String] = _emit_property_lines(child_node, null, ext_resources)
			for line in prop_lines:
				block += "\n" + line
			body_nodes.append(block)
		_append_inherited_nodes(child_node, base_map, ext_resources, body_nodes)


func _save_inherited_scene() -> Dictionary:
	if _inherited_base_path.is_empty() or not FileAccess.file_exists(_inherited_base_path):
		return _fail("invalid_argument", "Inherited base scene not found: " + _inherited_base_path)
	var base_resource: Resource = ResourceLoader.load(_inherited_base_path, "", ResourceLoader.CACHE_MODE_IGNORE) as Resource
	if base_resource == null or not (base_resource is PackedScene):
		return _fail("godot_error", "Failed to load inherited base scene: " + _inherited_base_path)
	var base_packed: PackedScene = base_resource
	var base_instance: Node = base_packed.instantiate()
	if base_instance == null:
		return _fail("godot_error", "Failed to instantiate inherited base scene: " + _inherited_base_path)
	var base_map: Dictionary = {}
	var current_map: Dictionary = {}
	_collect_node_map(base_instance, base_instance, base_map)
	_collect_node_map(_root, _root, current_map)
	for path in base_map.keys():
		if str(path) != "." and not current_map.has(path):
			base_instance.free()
			return _fail("invalid_argument", "Cannot save inherited scene after removing base node: " + str(path), "Edit the base scene instead or recreate the scene without inheritance.")
	var ext_resources: Dictionary = {}
	var base_id: String = _ensure_ext_resource(_inherited_base_path, "PackedScene", ext_resources)
	var body_nodes: Array[String] = []
	var root_lines: Array[String] = _emit_property_lines(_root, base_instance, ext_resources)
	var root_block: String = "[node name=\"%s\" instance=ExtResource(\"%s\")]" % [str(_root.name), base_id]
	for line in root_lines:
		root_block += "\n" + line
	body_nodes.append(root_block)
	_append_inherited_nodes(_root, base_map, ext_resources, body_nodes)
	var ext_lines: Array[String] = []
	for path in ext_resources.keys():
		var info: Dictionary = ext_resources[path]
		ext_lines.append("[ext_resource type=\"%s\" path=\"%s\" id=\"%s\"]" % [
			str(info.get("type", "Resource")),
			str(path).replace("\"", "\\\""),
			str(info.get("id", "")),
		])
	var text: String = "[gd_scene format=3]\n\n" + "\n".join(ext_lines) + "\n\n" + "\n\n".join(body_nodes) + "\n"
	base_instance.free()
	_ensure_directory_for_res_path(_scene_path)
	var absolute: String = ProjectSettings.globalize_path(_scene_path)
	var file: FileAccess = FileAccess.open(absolute, FileAccess.WRITE)
	if file == null:
		return _fail("godot_error", "Failed to write inherited scene: " + error_string(FileAccess.get_open_error()))
	file.store_string(text)
	file.close()
	_scene_disk_hash = _file_hash(_scene_path)
	_dirty = false
	_write_recovery()
	return _ok({"scene_path": _scene_path, "saved": true})


func _save_current(overwrite: bool = false) -> Dictionary:
	if _root == null:
		return _fail("invalid_argument", "No scene is open", "Call create_scene or open_scene first.")
	if _scene_path.is_empty():
		return _fail("invalid_argument", "Current scene has no saved path", "Use save_scene_as first.")
	var validated: Dictionary = _validate_res_path(_scene_path, SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	if not overwrite and not _scene_disk_hash.is_empty() and FileAccess.file_exists(_scene_path):
		var current_hash: String = _file_hash(_scene_path)
		if current_hash != _scene_disk_hash:
			return _fail("invalid_argument", "Scene file changed on disk since it was loaded", "Call reload_scene with discard=true or pass overwrite=true to replace external changes.")
	if not _inherited_base_path.is_empty() and _scene_path.to_lower().ends_with(".tscn"):
		return _save_inherited_scene()
	_ensure_owner_recursive(_root, _root)
	var packed: PackedScene = PackedScene.new()
	var pack_error: int = packed.pack(_root)
	if pack_error != OK:
		return _fail("godot_error", "Failed to pack scene: " + error_string(pack_error))
	_ensure_directory_for_res_path(_scene_path)
	var save_error: int = ResourceSaver.save(packed, _scene_path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save scene: " + error_string(save_error))
	_scene_disk_hash = _file_hash(_scene_path)
	_dirty = false
	_write_recovery()
	return _ok({"scene_path": _scene_path, "saved": true})


func _handle_save_scene(params: Dictionary) -> Dictionary:
	var overwrite_raw: Variant = params.get("overwrite", false)
	if typeof(overwrite_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "overwrite must be a boolean")
	var result: Dictionary = _save_current(bool(overwrite_raw))
	if not result.get("ok", false):
		return result
	return _ok({"scene_path": _scene_path, "saved": true, "dirty": _dirty})


func _handle_save_scene_as(params: Dictionary) -> Dictionary:
	var check: Dictionary = _require_scene()
	if not check.get("ok", false):
		return check
	var validated: Dictionary = _validate_res_path(params.get("path", null), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite_raw: Variant = params.get("overwrite", false)
	if typeof(overwrite_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "overwrite must be a boolean")
	var overwrite: bool = bool(overwrite_raw)
	if FileAccess.file_exists(path) and not overwrite and path != _scene_path:
		return _fail("invalid_argument", "Scene already exists: " + path, "Pass overwrite=true to replace it.")
	var old_path: String = _scene_path
	var old_disk_hash: String = _scene_disk_hash
	var same_path: bool = path == old_path
	_scene_path = path
	if not same_path:
		_scene_disk_hash = ""
	var result: Dictionary = _save_current(overwrite if same_path else true)
	if not result.get("ok", false):
		_scene_path = old_path
		_scene_disk_hash = old_disk_hash
		return result
	return _ok({"scene_path": _scene_path, "saved": true, "dirty": _dirty})


func _handle_file_deleted(params: Dictionary) -> Dictionary:
	var path_raw: Variant = params.get("path", null)
	if typeof(path_raw) != TYPE_STRING or str(path_raw).is_empty():
		return _fail("invalid_argument", "path must be a non-empty string")
	var path: String = str(path_raw)
	var closed: bool = _root != null and _scene_path == path
	if closed:
		_clear_scene()
	return _ok({"path": path, "closed": closed, "dirty": _dirty})


func _handle_delete_scene(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Scene not found: " + path, "Check the path and try again.")
	var is_current: bool = _root != null and _scene_path == path
	if is_current:
		var guard: Dictionary = _dirty_guard(params)
		if not guard.get("ok", false):
			return guard
	var remove_error: int = DirAccess.remove_absolute(ProjectSettings.globalize_path(path))
	if remove_error != OK:
		return _fail("godot_error", "Failed to delete scene: " + error_string(remove_error))
	if is_current:
		_clear_scene()
	else:
		_write_recovery()
	return _ok({"scene_path": path, "deleted": true, "closed": is_current, "dirty": _dirty})


func _handle_create_resource(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), EDITABLE_RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite_raw: Variant = params.get("overwrite", false)
	if typeof(overwrite_raw) != TYPE_BOOL:
		return _fail("invalid_argument", "overwrite must be a boolean")
	var overwrite: bool = bool(overwrite_raw)
	if FileAccess.file_exists(path) and not overwrite:
		return _fail("invalid_argument", "Resource already exists: " + path, "Use edit_resource or pass overwrite=true.")
	var resource_type_raw: Variant = params.get("resource_type", null)
	if typeof(resource_type_raw) != TYPE_STRING or str(resource_type_raw).is_empty():
		return _fail("invalid_argument", "resource_type must be a non-empty string")
	var instantiated: Dictionary = _instantiate_resource(str(resource_type_raw))
	if not instantiated.get("ok", false):
		return instantiated
	var resource: Resource = instantiated.get("result", null) as Resource
	var props_raw: Variant = params.get("properties", {})
	if props_raw != null:
		if typeof(props_raw) != TYPE_DICTIONARY:
			return _fail("invalid_argument", "properties must be an object")
		var applied: Dictionary = _apply_properties(resource, props_raw, false)
		if not applied.get("ok", false):
			return applied
	_ensure_directory_for_res_path(path)
	var save_error: int = ResourceSaver.save(resource, path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save resource: " + error_string(save_error))
	return _ok({"path": path, "resource_type": resource.get_class(), "saved": true})


func _handle_edit_resource(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), EDITABLE_RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Resource not found: " + path, "Check the path and try again.")
	var loaded: Resource = ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_REPLACE) as Resource
	if loaded == null:
		return _fail("godot_error", "Failed to load resource: " + path)
	var props_raw: Variant = params.get("properties", null)
	if typeof(props_raw) != TYPE_DICTIONARY:
		return _fail("invalid_argument", "properties must be an object")
	var applied: Dictionary = _apply_properties(loaded, props_raw, false)
	if not applied.get("ok", false):
		return applied
	var save_error: int = ResourceSaver.save(loaded, path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save resource: " + error_string(save_error))
	return _ok({"path": path, "resource_type": loaded.get_class(), "saved": true})


func _validate_setting_key(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING or str(raw).is_empty() or str(raw).contains(String.chr(0)):
		return _fail("invalid_argument", "Setting key must be a non-empty string")
	var key: String = str(raw)
	if key != key.strip_edges():
		return _fail("invalid_argument", "Setting key must not have leading or trailing whitespace")
	return _ok(key)


func _save_project_settings() -> Dictionary:
	var err: int = ProjectSettings.save()
	if err != OK:
		return _fail("godot_error", "Failed to save project settings: " + error_string(err))
	return _ok({})


func _handle_get_project_setting(params: Dictionary) -> Dictionary:
	var key_result: Dictionary = _validate_setting_key(params.get("key", null))
	if not key_result.get("ok", false):
		return key_result
	var key: String = str(key_result.get("result", ""))
	if not ProjectSettings.has_setting(key):
		return _ok({"key": key, "exists": false, "value": null})
	return _ok({"key": key, "exists": true, "value": _serialize_value(ProjectSettings.get_setting(key))})


func _setting_property_info(key: String) -> Dictionary:
	for prop in ProjectSettings.get_property_list():
		if str(prop.get("name", "")) == key:
			return prop
	return {}


func _handle_set_project_setting(params: Dictionary) -> Dictionary:
	var key_result: Dictionary = _validate_setting_key(params.get("key", null))
	if not key_result.get("ok", false):
		return key_result
	var key: String = str(key_result.get("result", ""))
	if key == "config_version":
		return _fail("invalid_argument", "config_version cannot be changed")
	var decoded: Dictionary = _decode_value(params.get("value", null))
	if not decoded.get("ok", false):
		return decoded
	var value: Variant = decoded.get("result", null)
	var info: Dictionary = _setting_property_info(key)
	if not info.is_empty():
		var prop_type: int = int(info.get("type", TYPE_NIL))
		var coerced: Dictionary = _coerce_for_property(prop_type, value)
		if not coerced.get("ok", false):
			return _fail(
				"invalid_argument",
				"Failed to set project setting: " + key + " (expected " + type_string(prop_type) + "): " + str(coerced.get("error", {}).get("message", "invalid value")),
				_property_type_hint(prop_type)
			)
		value = coerced.get("result", null)
	ProjectSettings.set_setting(key, value)
	var saved: Dictionary = _save_project_settings()
	if not saved.get("ok", false):
		return saved
	return _ok({"key": key, "value": _serialize_value(ProjectSettings.get_setting(key)), "saved": true})


func _validate_input_action_name(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING or str(raw).is_empty() or str(raw).contains(String.chr(0)):
		return _fail("invalid_argument", "Input action must be a non-empty string")
	return _ok(str(raw))


func _input_mouse_button(raw: Variant) -> Dictionary:
	if typeof(raw) == TYPE_INT or typeof(raw) == TYPE_FLOAT:
		var number: int = int(raw)
		if number <= 0:
			return _fail("invalid_argument", "Mouse button must be a positive integer or a button name")
		return _ok(number)
	if typeof(raw) == TYPE_STRING:
		var key: String = str(raw).to_lower()
		if INPUT_MOUSE_BUTTONS.has(key):
			return _ok(int(INPUT_MOUSE_BUTTONS[key]))
	return _fail("invalid_argument", "Unknown mouse button", "Use left, right, middle, wheel_up, wheel_down, or a positive integer.")


func _bool_option(item: Dictionary, key: String, default_value: bool) -> Dictionary:
	if not item.has(key):
		return _ok(default_value)
	var raw: Variant = item.get(key)
	if typeof(raw) != TYPE_BOOL:
		return _fail("invalid_argument", key + " must be a boolean")
	return _ok(bool(raw))


func _build_input_event(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_DICTIONARY:
		return _fail("invalid_argument", "Each input event must be an object")
	var item: Dictionary = raw
	var kind: String = str(item.get("type", ""))
	if kind == "key":
		var key_raw: Variant = item.get("key", null)
		if typeof(key_raw) != TYPE_STRING or str(key_raw).is_empty():
			return _fail("invalid_argument", "Key event needs a non-empty key name")
		var key_text: String = str(key_raw)
		var code: int = OS.find_keycode_from_string(key_text)
		if code == 0 and key_text.length() == 1:
			code = key_text.unicode_at(0)
		if code == 0:
			return _fail("invalid_argument", "Unknown key name: " + key_text)
		var physical_result: Dictionary = _bool_option(item, "physical", true)
		if not physical_result.get("ok", false):
			return physical_result
		var key_event: InputEventKey = InputEventKey.new()
		key_event.device = -1
		if bool(physical_result.get("result", true)):
			key_event.physical_keycode = code as Key
		else:
			key_event.keycode = code as Key
		for modifier in ["shift", "ctrl", "alt", "meta"]:
			var modifier_result: Dictionary = _bool_option(item, modifier, false)
			if not modifier_result.get("ok", false):
				return modifier_result
			var pressed_modifier: bool = bool(modifier_result.get("result", false))
			if modifier == "shift":
				key_event.shift_pressed = pressed_modifier
			elif modifier == "ctrl":
				key_event.ctrl_pressed = pressed_modifier
			elif modifier == "alt":
				key_event.alt_pressed = pressed_modifier
			else:
				key_event.meta_pressed = pressed_modifier
		return _ok(key_event)
	if kind == "mouse_button":
		var button_result: Dictionary = _input_mouse_button(item.get("button", "left"))
		if not button_result.get("ok", false):
			return button_result
		var click: InputEventMouseButton = InputEventMouseButton.new()
		click.device = -1
		click.button_index = int(button_result.get("result", 1)) as MouseButton
		return _ok(click)
	if kind == "joypad_button":
		var button_raw: Variant = item.get("button", null)
		if typeof(button_raw) != TYPE_INT and typeof(button_raw) != TYPE_FLOAT:
			return _fail("invalid_argument", "Joypad button must be an integer")
		if int(button_raw) < 0:
			return _fail("invalid_argument", "Joypad button must be non-negative")
		var joy_button: InputEventJoypadButton = InputEventJoypadButton.new()
		joy_button.device = -1
		joy_button.button_index = int(button_raw) as JoyButton
		return _ok(joy_button)
	if kind == "joypad_motion":
		var axis_raw: Variant = item.get("axis", null)
		if typeof(axis_raw) != TYPE_INT and typeof(axis_raw) != TYPE_FLOAT:
			return _fail("invalid_argument", "Joypad axis must be an integer")
		if int(axis_raw) < 0:
			return _fail("invalid_argument", "Joypad axis must be non-negative")
		var value_raw: Variant = item.get("value", 1.0)
		if typeof(value_raw) != TYPE_INT and typeof(value_raw) != TYPE_FLOAT:
			return _fail("invalid_argument", "Joypad motion value must be a number")
		var joy_motion: InputEventJoypadMotion = InputEventJoypadMotion.new()
		joy_motion.device = -1
		joy_motion.axis = int(axis_raw) as JoyAxis
		joy_motion.axis_value = clampf(float(value_raw), -1.0, 1.0)
		return _ok(joy_motion)
	return _fail("invalid_argument", "Unsupported input binding type: " + kind, "Use key, mouse_button, joypad_button, or joypad_motion.")


func _handle_set_input_action(params: Dictionary) -> Dictionary:
	var action_result: Dictionary = _validate_input_action_name(params.get("action", null))
	if not action_result.get("ok", false):
		return action_result
	var action: String = str(action_result.get("result", ""))
	var deadzone_raw: Variant = params.get("deadzone", 0.5)
	if typeof(deadzone_raw) != TYPE_INT and typeof(deadzone_raw) != TYPE_FLOAT:
		return _fail("invalid_argument", "deadzone must be a number")
	var deadzone: float = float(deadzone_raw)
	if is_nan(deadzone) or is_inf(deadzone) or deadzone < 0.0 or deadzone > 1.0:
		return _fail("invalid_argument", "deadzone must be between 0 and 1")
	var events_raw: Variant = params.get("events", null)
	if typeof(events_raw) != TYPE_ARRAY:
		return _fail("invalid_argument", "events must be a list")
	var event_list: Array = []
	for raw_event in events_raw:
		var built: Dictionary = _build_input_event(raw_event)
		if not built.get("ok", false):
			return built
		event_list.append(built.get("result"))
	ProjectSettings.set_setting("input/" + action, {"deadzone": deadzone, "events": event_list})
	var saved: Dictionary = _save_project_settings()
	if not saved.get("ok", false):
		return saved
	return _ok({"action": action, "deadzone": deadzone, "events": event_list.size(), "saved": true})


func _handle_remove_input_action(params: Dictionary) -> Dictionary:
	var action_result: Dictionary = _validate_input_action_name(params.get("action", null))
	if not action_result.get("ok", false):
		return action_result
	var action: String = str(action_result.get("result", ""))
	var key: String = "input/" + action
	var existed: bool = ProjectSettings.has_setting(key)
	if existed:
		ProjectSettings.clear(key)
	var saved: Dictionary = _save_project_settings()
	if not saved.get("ok", false):
		return saved
	return _ok({"action": action, "removed": existed, "saved": true})


func _serialize_input_event(event: Variant) -> Dictionary:
	if event is InputEventKey:
		var key_event: InputEventKey = event
		var code: int = key_event.physical_keycode
		var physical: bool = code != 0
		if not physical:
			code = key_event.keycode
		return {"type": "key", "key": OS.get_keycode_string(code as Key), "physical": physical}
	if event is InputEventMouseButton:
		var click: InputEventMouseButton = event
		return {"type": "mouse_button", "button": int(click.button_index)}
	if event is InputEventJoypadButton:
		var joy_button: InputEventJoypadButton = event
		return {"type": "joypad_button", "button": int(joy_button.button_index)}
	if event is InputEventJoypadMotion:
		var joy_motion: InputEventJoypadMotion = event
		return {"type": "joypad_motion", "axis": int(joy_motion.axis), "value": joy_motion.axis_value}
	return {"type": "unknown"}


func _handle_get_input_action(params: Dictionary) -> Dictionary:
	var action_result: Dictionary = _validate_input_action_name(params.get("action", null))
	if not action_result.get("ok", false):
		return action_result
	var action: String = str(action_result.get("result", ""))
	var key: String = "input/" + action
	if not ProjectSettings.has_setting(key):
		return _ok({"action": action, "exists": false, "deadzone": null, "events": null})
	var setting: Variant = ProjectSettings.get_setting(key)
	if typeof(setting) != TYPE_DICTIONARY:
		return _ok({"action": action, "exists": true, "deadzone": null, "events": []})
	var setting_dict: Dictionary = setting
	var serialized: Array = []
	var raw_events: Variant = setting_dict.get("events", [])
	if typeof(raw_events) == TYPE_ARRAY:
		for event in raw_events:
			serialized.append(_serialize_input_event(event))
	return _ok({
		"action": action,
		"exists": true,
		"deadzone": float(setting_dict.get("deadzone", 0.5)),
		"events": serialized,
	})


func _validate_autoload_name(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING or str(raw).is_empty() or str(raw).contains(String.chr(0)):
		return _fail("invalid_argument", "Autoload name must be a non-empty string")
	var name: String = str(raw)
	for index in range(name.length()):
		var ch: String = name.substr(index, 1)
		var code: int = ch.unicode_at(0)
		var is_alpha: bool = (code >= 65 and code <= 90) or (code >= 97 and code <= 122) or code == 95
		var is_digit: bool = code >= 48 and code <= 57
		if index == 0 and not is_alpha:
			return _fail("invalid_argument", "Autoload name must start with a letter or underscore")
		if index > 0 and not is_alpha and not is_digit:
			return _fail("invalid_argument", "Autoload name must contain only letters, digits, and underscores")
	return _ok(name)


func _handle_set_autoload(params: Dictionary) -> Dictionary:
	var name_result: Dictionary = _validate_autoload_name(params.get("name", null))
	if not name_result.get("ok", false):
		return name_result
	var name: String = str(name_result.get("result", ""))
	var path_result: Dictionary = _validate_res_path(params.get("path", null), ["gd"], "autoload script")
	if not path_result.get("ok", false):
		return path_result
	var path: String = str(path_result.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Autoload script not found: " + path)
	var enabled_result: Dictionary = _bool_option(params, "enabled", true)
	if not enabled_result.get("ok", false):
		return enabled_result
	var enabled: bool = bool(enabled_result.get("result", true))
	var value: String = ("*" if enabled else "") + path
	ProjectSettings.set_setting("autoload/" + name, value)
	var saved: Dictionary = _save_project_settings()
	if not saved.get("ok", false):
		return saved
	return _ok({"name": name, "path": path, "enabled": enabled, "saved": true})


func _handle_remove_autoload(params: Dictionary) -> Dictionary:
	var name_result: Dictionary = _validate_autoload_name(params.get("name", null))
	if not name_result.get("ok", false):
		return name_result
	var name: String = str(name_result.get("result", ""))
	var key: String = "autoload/" + name
	var existed: bool = ProjectSettings.has_setting(key)
	if existed:
		ProjectSettings.clear(key)
	var saved: Dictionary = _save_project_settings()
	if not saved.get("ok", false):
		return saved
	return _ok({"name": name, "removed": existed, "saved": true})


func _handle_list_autoloads() -> Dictionary:
	var autoloads: Array = []
	for prop in ProjectSettings.get_property_list():
		var prop_name: String = str(prop.get("name", ""))
		if not prop_name.begins_with("autoload/"):
			continue
		var name: String = prop_name.substr(9)
		var value: String = str(ProjectSettings.get_setting(prop_name))
		var enabled: bool = value.begins_with("*")
		var path: String = value.substr(1) if enabled else value
		autoloads.append({"name": name, "path": path, "enabled": enabled})
	autoloads.sort_custom(func(a: Dictionary, b: Dictionary) -> bool: return str(a.get("name", "")) < str(b.get("name", "")))
	return _ok({"autoloads": autoloads, "count": autoloads.size()})


func _finite_number(raw: Variant, label: String) -> Dictionary:
	if typeof(raw) != TYPE_INT and typeof(raw) != TYPE_FLOAT:
		return _fail("invalid_argument", label + " must be a number")
	var number: float = float(raw)
	if is_nan(number) or is_inf(number):
		return _fail("invalid_argument", label + " must be finite")
	return _ok(number)


func _animation_track_type(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", "Animation track type must be a string")
	match str(raw):
		"value":
			return _ok(Animation.TYPE_VALUE)
		"position_3d":
			return _ok(Animation.TYPE_POSITION_3D)
		"rotation_3d":
			return _ok(Animation.TYPE_ROTATION_3D)
		"scale_3d":
			return _ok(Animation.TYPE_SCALE_3D)
		"blend_shape":
			return _ok(Animation.TYPE_BLEND_SHAPE)
		"method":
			return _ok(Animation.TYPE_METHOD)
		"bezier":
			return _ok(Animation.TYPE_BEZIER)
		"audio":
			return _ok(Animation.TYPE_AUDIO)
		"animation":
			return _ok(Animation.TYPE_ANIMATION)
	return _fail("invalid_argument", "Unsupported animation track type: " + str(raw), "Use value, position_3d, rotation_3d, scale_3d, blend_shape, method, bezier, audio, or animation.")


func _animation_loop_mode(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", "loop_mode must be a string")
	match str(raw):
		"none":
			return _ok(Animation.LOOP_NONE)
		"linear":
			return _ok(Animation.LOOP_LINEAR)
		"pingpong":
			return _ok(Animation.LOOP_PINGPONG)
	return _fail("invalid_argument", "Unsupported loop_mode: " + str(raw), "Use none, linear, or pingpong.")


func _handle_create_animation(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), EDITABLE_RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite_result: Dictionary = _bool_option(params, "overwrite", false)
	if not overwrite_result.get("ok", false):
		return overwrite_result
	var overwrite: bool = bool(overwrite_result.get("result", false))
	if FileAccess.file_exists(path) and not overwrite:
		return _fail("invalid_argument", "Resource already exists: " + path, "Use overwrite=true to replace it.")
	var length_result: Dictionary = _finite_number(params.get("length", 1.0), "length")
	if not length_result.get("ok", false):
		return length_result
	var length: float = float(length_result.get("result", 1.0))
	if length <= 0.0:
		return _fail("invalid_argument", "length must be greater than 0")
	var loop_result: Dictionary = _animation_loop_mode(params.get("loop_mode", "none"))
	if not loop_result.get("ok", false):
		return loop_result
	var tracks_raw: Variant = params.get("tracks", [])
	if typeof(tracks_raw) != TYPE_ARRAY:
		return _fail("invalid_argument", "tracks must be a list")
	var animation: Animation = Animation.new()
	animation.length = length
	animation.loop_mode = int(loop_result.get("result", Animation.LOOP_NONE))
	var tracks: Array = tracks_raw
	for track_raw in tracks:
		if typeof(track_raw) != TYPE_DICTIONARY:
			return _fail("invalid_argument", "Each animation track must be an object")
		var track: Dictionary = track_raw
		var type_result: Dictionary = _animation_track_type(track.get("type", "value"))
		if not type_result.get("ok", false):
			return type_result
		var track_type: int = int(type_result.get("result", Animation.TYPE_VALUE))
		var track_path_raw: Variant = track.get("path", null)
		if typeof(track_path_raw) != TYPE_STRING or str(track_path_raw).is_empty():
			return _fail("invalid_argument", "Animation track path must be a non-empty string", 'Use a path like "Sprite2D:position".')
		var keys_raw: Variant = track.get("keys", null)
		if typeof(keys_raw) != TYPE_ARRAY:
			return _fail("invalid_argument", "Animation track keys must be a list")
		var track_index: int = animation.add_track(track_type)
		animation.track_set_path(track_index, NodePath(str(track_path_raw)))
		var keys: Array = keys_raw
		for key_raw in keys:
			if typeof(key_raw) != TYPE_DICTIONARY:
				return _fail("invalid_argument", "Each animation key must be an object")
			var key: Dictionary = key_raw
			var time_result: Dictionary = _finite_number(key.get("time", 0.0), "key time")
			if not time_result.get("ok", false):
				return time_result
			var time: float = float(time_result.get("result", 0.0))
			if time < 0.0:
				return _fail("invalid_argument", "Animation key time must be non-negative")
			var transition_result: Dictionary = _finite_number(key.get("transition", 1.0), "key transition")
			if not transition_result.get("ok", false):
				return transition_result
			var decoded: Dictionary = _decode_value(key.get("value", null))
			if not decoded.get("ok", false):
				return decoded
			var value: Variant = decoded.get("result", null)
			if track_type == Animation.TYPE_POSITION_3D or track_type == Animation.TYPE_ROTATION_3D or track_type == Animation.TYPE_SCALE_3D:
				var coerced: Dictionary = _coerce_for_property(TYPE_VECTOR3, value)
				if not coerced.get("ok", false):
					return coerced
				value = coerced.get("result", Vector3.ZERO)
			animation.track_insert_key(track_index, time, value, float(transition_result.get("result", 1.0)))
	_ensure_directory_for_res_path(path)
	var save_error: int = ResourceSaver.save(animation, path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save animation: " + error_string(save_error))
	return _ok({
		"path": path,
		"resource_type": "Animation",
		"tracks": animation.get_track_count(),
		"length": animation.length,
		"loop_mode": str(params.get("loop_mode", "none")),
		"saved": true,
	})


func _handle_list_audio_buses() -> Dictionary:
	var buses: Array = []
	for index in range(AudioServer.bus_count):
		buses.append({
			"index": index,
			"name": AudioServer.get_bus_name(index),
			"volume_db": AudioServer.get_bus_volume_db(index),
			"mute": AudioServer.is_bus_mute(index),
			"solo": AudioServer.is_bus_solo(index),
			"send": AudioServer.get_bus_send(index),
		})
	return _ok({"buses": buses, "count": buses.size()})


func _handle_set_audio_bus(params: Dictionary) -> Dictionary:
	var name_raw: Variant = params.get("name", null)
	if typeof(name_raw) != TYPE_STRING or str(name_raw).is_empty() or str(name_raw).contains(String.chr(0)):
		return _fail("invalid_argument", "Audio bus name must be a non-empty string")
	var bus_name: String = str(name_raw)
	var index: int = AudioServer.get_bus_index(bus_name)
	var created: bool = false
	if index < 0:
		index = AudioServer.bus_count
		AudioServer.add_bus(index)
		AudioServer.set_bus_name(index, bus_name)
		created = true
	var volume_raw: Variant = params.get("volume_db", null)
	if volume_raw != null:
		var volume_result: Dictionary = _finite_number(volume_raw, "volume_db")
		if not volume_result.get("ok", false):
			return volume_result
		AudioServer.set_bus_volume_db(index, float(volume_result.get("result", 0.0)))
	var mute_result: Dictionary = _bool_option(params, "mute", AudioServer.is_bus_mute(index))
	if not mute_result.get("ok", false):
		return mute_result
	AudioServer.set_bus_mute(index, bool(mute_result.get("result", false)))
	var solo_result: Dictionary = _bool_option(params, "solo", AudioServer.is_bus_solo(index))
	if not solo_result.get("ok", false):
		return solo_result
	AudioServer.set_bus_solo(index, bool(solo_result.get("result", false)))
	var send_raw: Variant = params.get("send", null)
	if send_raw != null:
		if typeof(send_raw) != TYPE_STRING or str(send_raw).is_empty():
			return _fail("invalid_argument", "send must be a non-empty bus name or null")
		var send_name: String = str(send_raw)
		if send_name == bus_name:
			return _fail("invalid_argument", "A bus cannot send to itself")
		if AudioServer.get_bus_index(send_name) < 0:
			return _fail("invalid_argument", "Send bus not found: " + send_name)
		AudioServer.set_bus_send(index, send_name)
	var layout: AudioBusLayout = AudioServer.generate_bus_layout()
	var layout_path_raw: Variant = ProjectSettings.get_setting("audio/buses/default_bus_layout", "res://default_bus_layout.tres")
	var layout_path: String = str(layout_path_raw) if typeof(layout_path_raw) == TYPE_STRING and not str(layout_path_raw).is_empty() else "res://default_bus_layout.tres"
	var validated: Dictionary = _validate_res_path(layout_path, EDITABLE_RESOURCE_EXTENSIONS, "audio bus layout")
	if not validated.get("ok", false):
		return validated
	layout_path = str(validated.get("result", layout_path))
	_ensure_directory_for_res_path(layout_path)
	var save_error: int = ResourceSaver.save(layout, layout_path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save audio bus layout: " + error_string(save_error))
	return _ok({
		"name": bus_name,
		"index": index,
		"created": created,
		"volume_db": AudioServer.get_bus_volume_db(index),
		"mute": AudioServer.is_bus_mute(index),
		"solo": AudioServer.is_bus_solo(index),
		"send": AudioServer.get_bus_send(index),
		"path": layout_path,
		"saved": true,
	})


func _apply_theme_entries(theme: Theme, entries: Variant) -> Dictionary:
	if typeof(entries) != TYPE_ARRAY:
		return _fail("invalid_argument", "properties must be a list")
	var applied: Array = []
	for entry_raw in entries:
		if typeof(entry_raw) != TYPE_DICTIONARY:
			return _fail("invalid_argument", "Each theme property must be an object")
		var entry: Dictionary = entry_raw
		var kind_raw: Variant = entry.get("kind", "color")
		if typeof(kind_raw) != TYPE_STRING:
			return _fail("invalid_argument", "Theme property kind must be a string")
		var kind: String = str(kind_raw)
		var theme_type_raw: Variant = entry.get("theme_type", null)
		var name_raw: Variant = entry.get("name", null)
		if typeof(theme_type_raw) != TYPE_STRING or str(theme_type_raw).is_empty():
			return _fail("invalid_argument", "Theme property theme_type must be a non-empty string")
		if typeof(name_raw) != TYPE_STRING or str(name_raw).is_empty():
			return _fail("invalid_argument", "Theme property name must be a non-empty string")
		var theme_type: String = str(theme_type_raw)
		var item_name: String = str(name_raw)
		var decoded: Dictionary = _decode_value(entry.get("value", null))
		if not decoded.get("ok", false):
			return decoded
		var value: Variant = decoded.get("result", null)
		if kind == "color":
			var coerced: Dictionary = _coerce_for_property(TYPE_COLOR, value)
			if not coerced.get("ok", false):
				return coerced
			theme.set_color(item_name, theme_type, coerced.get("result", Color.WHITE))
		elif kind == "font_size" or kind == "constant":
			var coerced: Dictionary = _coerce_for_property(TYPE_INT, value)
			if not coerced.get("ok", false):
				return coerced
			if kind == "font_size":
				theme.set_font_size(item_name, theme_type, int(coerced.get("result", 0)))
			else:
				theme.set_constant(item_name, theme_type, int(coerced.get("result", 0)))
		elif kind == "default_font_size":
			var coerced: Dictionary = _coerce_for_property(TYPE_INT, value)
			if not coerced.get("ok", false):
				return coerced
			theme.default_font_size = int(coerced.get("result", 0))
		else:
			return _fail("invalid_argument", "Unsupported theme property kind: " + kind, "Use color, font_size, constant, or default_font_size.")
		applied.append({"kind": kind, "theme_type": theme_type, "name": item_name})
	return _ok(applied)


func _handle_create_theme(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), EDITABLE_RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	var overwrite_result: Dictionary = _bool_option(params, "overwrite", false)
	if not overwrite_result.get("ok", false):
		return overwrite_result
	var overwrite: bool = bool(overwrite_result.get("result", false))
	if FileAccess.file_exists(path) and not overwrite:
		return _fail("invalid_argument", "Resource already exists: " + path, "Use edit_theme or pass overwrite=true.")
	var theme: Theme = Theme.new()
	var applied_result: Dictionary = _apply_theme_entries(theme, params.get("properties", []))
	if not applied_result.get("ok", false):
		return applied_result
	_ensure_directory_for_res_path(path)
	var save_error: int = ResourceSaver.save(theme, path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save theme: " + error_string(save_error))
	return _ok({"path": path, "resource_type": "Theme", "applied": applied_result.get("result", []), "saved": true})


func _handle_edit_theme(params: Dictionary) -> Dictionary:
	var validated: Dictionary = _validate_res_path(params.get("path", null), EDITABLE_RESOURCE_EXTENSIONS, "resource")
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", ""))
	if not FileAccess.file_exists(path):
		return _fail("not_found", "Theme not found: " + path, "Use create_theme first.")
	var loaded: Resource = ResourceLoader.load(path, "", ResourceLoader.CACHE_MODE_REPLACE) as Resource
	if loaded == null or not (loaded is Theme):
		return _fail("godot_error", "Failed to load Theme: " + path)
	var theme: Theme = loaded
	var applied_result: Dictionary = _apply_theme_entries(theme, params.get("properties", []))
	if not applied_result.get("ok", false):
		return applied_result
	var save_error: int = ResourceSaver.save(theme, path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save theme: " + error_string(save_error))
	return _ok({"path": path, "resource_type": "Theme", "applied": applied_result.get("result", []), "saved": true})
