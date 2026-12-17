extends SceneTree

const PROTOCOL_VERSION: int = 1
const MAX_REQUEST_BYTES: int = 16 * 1024 * 1024
const RECOVERY_DIR: String = "res://.godot/gdmcp"
const RECOVERY_SCENE: String = "res://.godot/gdmcp/recovery.scn"
const RECOVERY_META: String = "res://.godot/gdmcp/recovery.json"
const SCENE_EXTENSIONS: Array[String] = ["tscn", "scn"]
const RESOURCE_EXTENSIONS: Array[String] = ["tres", "res", "theme", "material", "gdshader", "shader"]
const TYPED_VALUE_NAMES: Array[String] = [
	"Vector2",
	"Vector2i",
	"Vector3",
	"Vector3i",
	"Vector4",
	"Vector4i",
	"Color",
	"NodePath",
	"StringName",
	"Array",
	"Dictionary",
	"Resource",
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
	process_frame.connect(_on_frame)


func _finalize() -> void:
	for state in _peers:
		state.closed = true
		state.peer.disconnect_from_host()
		state.buffer.clear()
	_peers.clear()
	_server.stop()
	if _clean_shutdown:
		_clear_recovery()
	if _root != null:
		_root.free()
		_root = null


func _on_frame() -> void:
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
	OS.delay_msec(1)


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
		"remove_node":
			return _handle_remove_node(params)
		"attach_script":
			return _handle_attach_script(params)
		"save_scene":
			return _handle_save_scene()
		"save_scene_as":
			return _handle_save_scene_as(params)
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
	_dirty = false
	_clear_recovery()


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
	file.store_string(JSON.stringify({"scene_path": _scene_path, "dirty": _dirty}))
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
	var tree: Dictionary = _node_tree(_root, ".", include_properties)
	return _ok({
		"scene_path": _scene_path,
		"dirty": _dirty,
		"root": tree,
	})


func _node_tree(node: Node, path: String, include_properties: bool) -> Dictionary:
	var data: Dictionary = {
		"name": str(node.name),
		"type": node.get_class(),
		"path": path,
		"script": _script_path(node),
		"children": [],
	}
	if include_properties:
		data["properties"] = _node_properties(node)
	var children: Array = []
	for child in node.get_children():
		var child_node: Node = child
		var child_path: String = str(child_node.name) if path == "." else path + "/" + str(child_node.name)
		children.append(_node_tree(child_node, child_path, include_properties))
	data["children"] = children
	return data


func _script_path(node: Node) -> Variant:
	var script: Script = node.get_script() as Script
	if script == null or script.resource_path.is_empty():
		return null
	return script.resource_path


func _node_properties(node: Node) -> Dictionary:
	var result: Dictionary = {}
	for prop in node.get_property_list():
		var prop_name: String = str(prop.get("name", ""))
		if prop_name.is_empty() or INTERNAL_PROPERTIES.has(prop_name) or prop_name.begins_with("_"):
			continue
		var usage: int = int(prop.get("usage", 0))
		if (usage & PROPERTY_USAGE_CATEGORY) != 0 or (usage & PROPERTY_USAGE_GROUP) != 0 or (usage & PROPERTY_USAGE_SUBGROUP) != 0:
			continue
		if (usage & PROPERTY_USAGE_SCRIPT_VARIABLE) == 0 and (usage & PROPERTY_USAGE_STORAGE) == 0:
			continue
		result[prop_name] = _serialize_value(node.get(prop_name))
	return result


func _serialize_value(value: Variant) -> Variant:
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
				items.append(_serialize_value(item))
			return {"type": "Array", "value": items}
		TYPE_DICTIONARY:
			var mapping: Dictionary = {}
			var source: Dictionary = value
			for key in source.keys():
				mapping[str(key)] = _serialize_value(source[key])
			return {"type": "Dictionary", "value": mapping}
		TYPE_OBJECT:
			if value == null:
				return null
			var object: Object = value
			if object is Resource:
				var resource: Resource = object
				if not resource.resource_path.is_empty():
					return {"type": "Resource", "path": resource.resource_path}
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
	if type_name == "Color":
		var raw_color: Variant = mapping.get("value", null)
		if typeof(raw_color) != TYPE_ARRAY:
			return _fail("invalid_argument", "Color value must be a list")
		var raw_items: Array = raw_color
		if raw_items.size() != 3 and raw_items.size() != 4:
			return _fail("invalid_argument", "Color needs 3 or 4 numbers")
		for item in raw_items:
			if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
				return _fail("invalid_argument", "Color values must be numbers")
		var alpha: float = float(raw_items[3]) if raw_items.size() == 4 else 1.0
		return _ok(Color(float(raw_items[0]), float(raw_items[1]), float(raw_items[2]), alpha))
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
	if type_name == "Resource":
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
	return _fail("invalid_argument", "Unsupported typed value: " + type_name)


func _find_property(node: Object, name: String) -> Dictionary:
	for prop in node.get_property_list():
		if str(prop.get("name", "")) == name:
			return prop
	return {}


func _coerce_for_property(prop_type: int, value: Variant) -> Variant:
	if prop_type == TYPE_INT and typeof(value) == TYPE_FLOAT:
		return int(value)
	if prop_type == TYPE_FLOAT and typeof(value) == TYPE_INT:
		return float(value)
	return value


func _types_compatible(expected: int, actual: int) -> bool:
	if expected == actual:
		return true
	if expected == TYPE_STRING and actual == TYPE_STRING_NAME:
		return true
	if expected == TYPE_STRING_NAME and actual == TYPE_STRING:
		return true
	return false


func _apply_properties(node: Node, properties: Dictionary) -> Dictionary:
	for key in properties.keys():
		if typeof(key) != TYPE_STRING or str(key).is_empty():
			return _fail("invalid_argument", "Property names must be non-empty strings")
		var prop_name: String = key
		if prop_name == "name":
			return _fail("invalid_argument", "Property 'name' cannot be set directly", "Set the name when adding a node.")
		var info: Dictionary = _find_property(node, prop_name)
		if info.is_empty():
			return _fail("invalid_argument", "Unknown property: " + prop_name, "Use get_scene_tree to inspect property names.")
		var decoded: Dictionary = _decode_value(properties[key])
		if not decoded.get("ok", false):
			return decoded
		var value: Variant = _coerce_for_property(int(info.get("type", TYPE_NIL)), decoded.get("result", null))
		node.set(prop_name, value)
		var current: Variant = node.get(prop_name)
		if not _types_compatible(typeof(value), typeof(current)):
			return _fail("invalid_argument", "Failed to set property: " + prop_name, "Check the property type and value.")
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
	var old_dirty: bool = _dirty
	_root = root
	_scene_path = path
	_dirty = true
	var saved: Dictionary = _save_current()
	if not saved.get("ok", false):
		_root = old_root
		_scene_path = old_path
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
			var applied: Dictionary = _apply_properties(node, props)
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
	var applied: Dictionary = _apply_properties(node, properties)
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


func _save_current() -> Dictionary:
	if _root == null:
		return _fail("invalid_argument", "No scene is open", "Call create_scene or open_scene first.")
	if _scene_path.is_empty():
		return _fail("invalid_argument", "Current scene has no saved path", "Use save_scene_as first.")
	var validated: Dictionary = _validate_res_path(_scene_path, SCENE_EXTENSIONS, "scene")
	if not validated.get("ok", false):
		return validated
	_ensure_owner_recursive(_root, _root)
	var packed: PackedScene = PackedScene.new()
	var pack_error: int = packed.pack(_root)
	if pack_error != OK:
		return _fail("godot_error", "Failed to pack scene: " + error_string(pack_error))
	_ensure_directory_for_res_path(_scene_path)
	var save_error: int = ResourceSaver.save(packed, _scene_path)
	if save_error != OK:
		return _fail("godot_error", "Failed to save scene: " + error_string(save_error))
	_dirty = false
	_write_recovery()
	return _ok({"scene_path": _scene_path, "saved": true})


func _handle_save_scene() -> Dictionary:
	var result: Dictionary = _save_current()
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
	var overwrite: bool = bool(params.get("overwrite", false))
	if FileAccess.file_exists(path) and not overwrite and path != _scene_path:
		return _fail("invalid_argument", "Scene already exists: " + path, "Pass overwrite=true to replace it.")
	var old_path: String = _scene_path
	_scene_path = path
	var result: Dictionary = _save_current()
	if not result.get("ok", false):
		_scene_path = old_path
		return result
	return _ok({"scene_path": _scene_path, "saved": true, "dirty": _dirty})
