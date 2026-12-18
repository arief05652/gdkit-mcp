extends SceneTree

const MAX_REQUEST_BYTES: int = 16 * 1024 * 1024
const MOUSE_BUTTONS: Dictionary = {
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

class Peer:
	var peer: StreamPeerTCP
	var buffer: PackedByteArray = PackedByteArray()
	var closed: bool = false

	func _init(connection: StreamPeerTCP) -> void:
		peer = connection

var _server: TCPServer = TCPServer.new()
var _peers: Array[Peer] = []
var _token: String = ""
var _port: int = 0
var _scene_path: String = ""

func _initialize() -> void:
	_token = OS.get_environment("GDMCP_BRIDGE_TOKEN")
	_port = int(OS.get_environment("GDMCP_BRIDGE_PORT"))
	_scene_path = OS.get_environment("GDMCP_BRIDGE_SCENE")
	if _scene_path.is_empty():
		_scene_path = str(ProjectSettings.get_setting("application/run/main_scene", ""))
	if _token.is_empty() or _port <= 0 or _port > 65535:
		printerr("gdmcp bridge: missing token or invalid port")
		quit(2)
		return
	if _scene_path.is_empty():
		printerr("gdmcp bridge: no scene to run")
		quit(4)
		return
	if not ResourceLoader.exists(_scene_path):
		printerr("gdmcp bridge: scene not found: ", _scene_path)
		quit(4)
		return
	var packed: PackedScene = load(_scene_path) as PackedScene
	if packed == null:
		printerr("gdmcp bridge: failed to load scene: ", _scene_path)
		quit(5)
		return
	var instance: Node = packed.instantiate()
	if instance == null:
		printerr("gdmcp bridge: failed to instantiate scene: ", _scene_path)
		quit(5)
		return
	var err: int = _server.listen(_port, "127.0.0.1")
	if err != OK:
		printerr("gdmcp bridge: listen failed: ", err)
		quit(3)
		return
	root.add_child(instance)
	current_scene = instance
	print("gdmcp bridge listening on 127.0.0.1:", _port)
	process_frame.connect(_on_frame)

func _finalize() -> void:
	for state in _peers:
		state.closed = true
		state.peer.disconnect_from_host()
		state.buffer.clear()
	_peers.clear()
	_server.stop()

func _on_frame() -> void:
	while _server.is_connection_available():
		var connection: StreamPeerTCP = _server.take_connection()
		if connection != null:
			_peers.append(Peer.new(connection))
	var snapshot: Array[Peer] = _peers.duplicate()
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

func _close_peer(state: Peer) -> void:
	if state.closed:
		return
	state.closed = true
	state.peer.disconnect_from_host()
	state.buffer.clear()
	_peers.erase(state)

func _process_peer_buffer(state: Peer) -> void:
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

func _send_response(state: Peer, response: Dictionary) -> void:
	if state.closed or state.peer.get_status() != StreamPeerTCP.STATUS_CONNECTED:
		return
	var line: String = JSON.stringify(response) + "\n"
	state.peer.put_data(line.to_utf8_buffer())

func _error_dict(code: String, message: String, hint: String = "") -> Dictionary:
	var error: Dictionary = {"code": code, "message": message}
	if not hint.is_empty():
		error["hint"] = hint
	return error

func _ok(result: Variant = {}) -> Dictionary:
	return {"ok": true, "result": result}

func _fail(code: String, message: String, hint: String = "") -> Dictionary:
	return {"ok": false, "error": _error_dict(code, message, hint)}

func _handle_line(state: Peer, line: String) -> void:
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
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("unauthorized", "Authentication failed", "Use the token from the game bridge handshake.")})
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
	var method_name: String = str(method)
	if method_name == "screenshot":
		_start_screenshot(state, request_id, params)
		return
	var outcome: Dictionary = _dispatch(method_name, params)
	if outcome.get("ok", false):
		_send_response(state, {"id": request_id, "ok": true, "result": outcome.get("result", {})})
	else:
		_send_response(state, {"id": request_id, "ok": false, "error": outcome.get("error", _error_dict("godot_error", "Bridge request failed"))})

func _dispatch(method: String, params: Dictionary) -> Dictionary:
	match method:
		"hello":
			return _ok({
				"pid": OS.get_process_id(),
				"scene_path": _scene_path,
				"headless": DisplayServer.get_name() == "headless",
			})
		"input":
			return _handle_input(params)
		"get_scene_tree":
			return _handle_get_scene_tree(params)
		"get_node_info":
			return _handle_get_node_info(params)
		"get_ui_elements":
			return _handle_get_ui_elements(params)
		"get_state":
			return _handle_get_state()
		"eval":
			return _handle_eval(params)
		_:
			return _fail("invalid_argument", "Unknown method: " + method)

func _number_pair(raw: Variant, label: String) -> Dictionary:
	if typeof(raw) != TYPE_ARRAY:
		return _fail("invalid_argument", label + " must be a list of two numbers")
	var items: Array = raw
	if items.size() != 2:
		return _fail("invalid_argument", label + " must contain exactly two numbers")
	for item in items:
		if typeof(item) != TYPE_FLOAT and typeof(item) != TYPE_INT:
			return _fail("invalid_argument", label + " values must be numbers")
	return _ok(Vector2(float(items[0]), float(items[1])))

func _mouse_button(raw: Variant) -> Dictionary:
	if typeof(raw) == TYPE_INT or typeof(raw) == TYPE_FLOAT:
		var number: int = int(raw)
		if number <= 0:
			return _fail("invalid_argument", "Mouse button must be a positive integer or a button name")
		return _ok(number)
	if typeof(raw) == TYPE_STRING:
		var key: String = str(raw).to_lower()
		if MOUSE_BUTTONS.has(key):
			return _ok(int(MOUSE_BUTTONS[key]))
	return _fail("invalid_argument", "Unknown mouse button", "Use left, right, middle, wheel_up, wheel_down, wheel_left, wheel_right, xbutton1, xbutton2, or a positive integer.")

func _decode_input(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_DICTIONARY:
		return _fail("invalid_argument", "Each input event must be an object")
	var item: Dictionary = raw
	var kind: String = str(item.get("type", ""))
	if kind == "action":
		var action: Variant = item.get("action", null)
		if typeof(action) != TYPE_STRING or str(action).is_empty():
			return _fail("invalid_argument", "Action input needs a non-empty action name")
		var pressed: Variant = item.get("pressed", true)
		if typeof(pressed) != TYPE_BOOL:
			return _fail("invalid_argument", "Action pressed must be a boolean")
		var strength: float = 1.0
		if item.has("strength"):
			var strength_raw: Variant = item.get("strength")
			if typeof(strength_raw) != TYPE_FLOAT and typeof(strength_raw) != TYPE_INT:
				return _fail("invalid_argument", "Action strength must be a number")
			strength = clampf(float(strength_raw), 0.0, 1.0)
		var action_event: InputEventAction = InputEventAction.new()
		action_event.action = StringName(str(action))
		action_event.pressed = bool(pressed)
		action_event.strength = strength
		return _ok(action_event)
	if kind == "key":
		var key_raw: Variant = item.get("key", null)
		if typeof(key_raw) != TYPE_STRING or str(key_raw).is_empty():
			return _fail("invalid_argument", "Key input needs a non-empty key name")
		var key_text: String = str(key_raw)
		var code: int = OS.find_keycode_from_string(key_text)
		if code == 0 and key_text.length() == 1:
			code = key_text.unicode_at(0)
		if code == 0:
			return _fail("invalid_argument", "Unknown key name: " + key_text, "Use Godot key names like Space, Enter, Escape, A, or Left.")
		var key_pressed: Variant = item.get("pressed", true)
		if typeof(key_pressed) != TYPE_BOOL:
			return _fail("invalid_argument", "Key pressed must be a boolean")
		var key_event: InputEventKey = InputEventKey.new()
		key_event.keycode = code as Key
		key_event.physical_keycode = code as Key
		key_event.pressed = bool(key_pressed)
		if key_event.pressed:
			if key_text.length() == 1:
				key_event.unicode = key_text.unicode_at(0)
			elif code >= 32 and code <= 126:
				key_event.unicode = code
		return _ok(key_event)
	if kind == "mouse_motion":
		var position_result: Dictionary = _number_pair(item.get("position", null), "Mouse position")
		if not position_result.get("ok", false):
			return position_result
		var relative: Vector2 = Vector2.ZERO
		if item.has("relative"):
			var relative_result: Dictionary = _number_pair(item.get("relative"), "Mouse relative")
			if not relative_result.get("ok", false):
				return relative_result
			relative = relative_result.get("result", Vector2.ZERO)
		var motion: InputEventMouseMotion = InputEventMouseMotion.new()
		motion.position = position_result.get("result", Vector2.ZERO)
		motion.global_position = motion.position
		motion.relative = relative
		return _ok(motion)
	if kind == "mouse_button":
		var position_result: Dictionary = _number_pair(item.get("position", null), "Mouse position")
		if not position_result.get("ok", false):
			return position_result
		var button_result: Dictionary = _mouse_button(item.get("button", "left"))
		if not button_result.get("ok", false):
			return button_result
		var button_pressed: Variant = item.get("pressed", true)
		if typeof(button_pressed) != TYPE_BOOL:
			return _fail("invalid_argument", "Mouse button pressed must be a boolean")
		var click: InputEventMouseButton = InputEventMouseButton.new()
		click.position = position_result.get("result", Vector2.ZERO)
		click.global_position = click.position
		click.button_index = int(button_result.get("result", 1)) as MouseButton
		click.pressed = bool(button_pressed)
		if item.has("double_click"):
			if typeof(item.get("double_click")) != TYPE_BOOL:
				return _fail("invalid_argument", "double_click must be a boolean")
			click.double_click = bool(item.get("double_click"))
		return _ok(click)
	return _fail("invalid_argument", "Unsupported input event type: " + kind, "Use action, key, mouse_motion, or mouse_button.")

func _handle_input(params: Dictionary) -> Dictionary:
	var raw_events: Variant = params.get("events", null)
	if typeof(raw_events) != TYPE_ARRAY:
		return _fail("invalid_argument", "events must be a list")
	var items: Array = raw_events
	if items.is_empty():
		return _fail("invalid_argument", "events must not be empty")
	var events: Array[InputEvent] = []
	for item in items:
		var decoded: Dictionary = _decode_input(item)
		if not decoded.get("ok", false):
			return decoded
		events.append(decoded.get("result") as InputEvent)
	for event in events:
		Input.parse_input_event(event)
	Input.flush_buffered_events()
	return _ok({"sent": events.size()})

func _start_screenshot(state: Peer, request_id: Variant, params: Dictionary) -> void:
	var path_raw: Variant = params.get("path", null)
	if typeof(path_raw) != TYPE_STRING or not str(path_raw).begins_with("res://") or str(path_raw).contains("..") or str(path_raw).contains("\\"):
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("invalid_argument", "Screenshot path must be a res:// path inside the project")})
		return
	_capture_to_file(state, request_id, str(path_raw))

func _capture_to_file(state: Peer, request_id: Variant, path: String) -> void:
	if DisplayServer.get_name() == "headless":
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("godot_error", "Screenshot requires a non-headless game window", "Run the game without headless=true.")})
		return
	await RenderingServer.frame_post_draw
	var image: Image = root.get_texture().get_image()
	if image == null:
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("godot_error", "Viewport image unavailable")})
		return
	var absolute: String = ProjectSettings.globalize_path(path)
	var dir: String = absolute.get_base_dir()
	if not DirAccess.dir_exists_absolute(dir):
		var dir_err: int = DirAccess.make_dir_recursive_absolute(dir)
		if dir_err != OK:
			_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("godot_error", "Failed to create screenshot directory: " + error_string(dir_err))})
			return
	var err: int = image.save_png(absolute)
	if err != OK:
		_send_response(state, {"id": request_id, "ok": false, "error": _error_dict("godot_error", "Failed to save screenshot: " + error_string(err))})
		return
	_send_response(state, {"id": request_id, "ok": true, "result": {"path": path, "width": image.get_width(), "height": image.get_height(), "bytes": FileAccess.get_file_as_bytes(path).size()}})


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

var _ui_truncated: bool = false


func _scene_root_node() -> Node:
	if current_scene != null:
		return current_scene
	if root != null and root.get_child_count() > 0:
		return root.get_child(0)
	return null


func _validate_bridge_node_path(raw: Variant) -> Dictionary:
	if typeof(raw) != TYPE_STRING:
		return _fail("invalid_argument", "Node path must be a string")
	var text: String = str(raw)
	if text.is_empty() or text == ".":
		return _ok(".")
	if text.begins_with("/") or text.begins_with("\\") or text.contains("\\"):
		return _fail("invalid_argument", "Node path must be relative to the scene root: " + text)
	while text.begins_with("./"):
		text = text.substr(2)
	if text.is_empty() or text == ".":
		return _ok(".")
	for part in text.split("/"):
		if part.is_empty() or part == "." or part == "..":
			return _fail("invalid_argument", "Invalid node path: " + text, "Use a path like Player/Sprite2D relative to the scene root.")
		if part.contains(String.chr(0)) or part.contains(":") or part.contains("@"):
			return _fail("invalid_argument", "Invalid node path: " + text)
	return _ok(text)


func _lookup_scene_node(raw: Variant) -> Dictionary:
	var validated: Dictionary = _validate_bridge_node_path(raw)
	if not validated.get("ok", false):
		return validated
	var path: String = str(validated.get("result", "."))
	var scene_root: Node = _scene_root_node()
	if scene_root == null:
		return _fail("godot_error", "Game scene is not available")
	var node: Node = scene_root
	if path != ".":
		node = scene_root.get_node_or_null(NodePath(path))
	if node == null:
		return _fail("not_found", "Node not found: " + path, "Use get_game_tree to inspect node paths.")
	return _ok({"node": node, "path": path})


func _script_path(node: Node) -> Variant:
	var script: Script = node.get_script() as Script
	if script == null or script.resource_path.is_empty():
		return null
	return script.resource_path


func _node_groups(node: Node) -> Array:
	var groups: Array = []
	for group in node.get_groups():
		var group_name: String = str(group)
		if not group_name.begins_with("_"):
			groups.append(group_name)
	return groups


func _has_property(source: Object, prop_name: String) -> bool:
	for prop in source.get_property_list():
		if str(prop.get("name", "")) == prop_name:
			return true
	return false


func _game_node_tree(node: Node, path: String, include_properties: bool, prop_filter: Array[String], depth: int, max_depth: int) -> Dictionary:
	var data: Dictionary = {
		"name": str(node.name),
		"type": node.get_class(),
		"path": path,
		"script": _script_path(node),
		"groups": _node_groups(node),
		"children": [],
	}
	if include_properties:
		data["properties"] = _object_properties(node, 0, prop_filter)
	if depth < max_depth:
		var children: Array = []
		for child in node.get_children():
			var child_node: Node = child
			var child_path: String = str(child_node.name) if path == "." else path + "/" + str(child_node.name)
			children.append(_game_node_tree(child_node, child_path, include_properties, prop_filter, depth + 1, max_depth))
		data["children"] = children
	return data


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


func _handle_get_scene_tree(params: Dictionary) -> Dictionary:
	var scene_root: Node = _scene_root_node()
	if scene_root == null:
		return _fail("godot_error", "Game scene is not available")
	var include_properties: bool = true
	if params.has("include_properties"):
		if typeof(params.get("include_properties")) != TYPE_BOOL:
			return _fail("invalid_argument", "include_properties must be a boolean")
		include_properties = bool(params.get("include_properties"))
	var start_node: Node = scene_root
	var start_path: String = "."
	var node_path_raw: Variant = params.get("node_path", null)
	if node_path_raw != null:
		var lookup: Dictionary = _lookup_scene_node(node_path_raw)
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
	var max_depth: int = 32
	if params.has("max_depth"):
		var depth_raw: Variant = params.get("max_depth")
		if typeof(depth_raw) != TYPE_INT and typeof(depth_raw) != TYPE_FLOAT:
			return _fail("invalid_argument", "max_depth must be an integer")
		max_depth = int(depth_raw)
		if max_depth < 1 or max_depth > 128:
			return _fail("invalid_argument", "max_depth must be between 1 and 128")
	return _ok({
		"scene_path": _scene_path,
		"root": _game_node_tree(start_node, start_path, include_properties, prop_filter, 0, max_depth),
	})


func _handle_get_node_info(params: Dictionary) -> Dictionary:
	var lookup: Dictionary = _lookup_scene_node(params.get("node_path", "."))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var node: Node = info.get("node", null) as Node
	var path: String = str(info.get("path", "."))
	var prop_filter: Array[String] = []
	var props_raw: Variant = params.get("properties", null)
	if typeof(props_raw) == TYPE_ARRAY:
		for item in props_raw:
			if typeof(item) == TYPE_STRING and not str(item).is_empty():
				prop_filter.append(str(item))
	return _ok({
		"path": path,
		"name": str(node.name),
		"type": node.get_class(),
		"script": _script_path(node),
		"groups": _node_groups(node),
		"properties": _object_properties(node, 0, prop_filter),
		"child_count": node.get_child_count(),
	})


func _collect_ui_elements(node: Node, path: String, elements: Array, visible_only: bool, max_results: int) -> void:
	if node is Control:
		var control: Control = node as Control
		if not visible_only or control.is_visible_in_tree():
			if elements.size() >= max_results:
				_ui_truncated = true
			else:
				var rect: Rect2 = control.get_global_rect()
				var text_value: Variant = null
				if _has_property(control, "text"):
					var text_raw: Variant = control.get("text")
					if typeof(text_raw) == TYPE_STRING or typeof(text_raw) == TYPE_STRING_NAME:
						text_value = str(text_raw)
				var disabled_value: Variant = null
				if _has_property(control, "disabled"):
					disabled_value = bool(control.get("disabled"))
				elements.append({
					"path": path,
					"name": str(control.name),
					"type": control.get_class(),
					"text": text_value,
					"visible": control.visible,
					"visible_in_tree": control.is_visible_in_tree(),
					"disabled": disabled_value,
					"rect": [rect.position.x, rect.position.y, rect.size.x, rect.size.y],
				})
	for child in node.get_children():
		var child_node: Node = child
		var child_path: String = str(child_node.name) if path == "." else path + "/" + str(child_node.name)
		_collect_ui_elements(child_node, child_path, elements, visible_only, max_results)


func _handle_get_ui_elements(params: Dictionary) -> Dictionary:
	var scene_root: Node = _scene_root_node()
	if scene_root == null:
		return _fail("godot_error", "Game scene is not available")
	var visible_only: bool = false
	if params.has("visible_only"):
		if typeof(params.get("visible_only")) != TYPE_BOOL:
			return _fail("invalid_argument", "visible_only must be a boolean")
		visible_only = bool(params.get("visible_only"))
	var max_results: int = 500
	if params.has("max_results"):
		var max_raw: Variant = params.get("max_results")
		if typeof(max_raw) != TYPE_INT and typeof(max_raw) != TYPE_FLOAT:
			return _fail("invalid_argument", "max_results must be an integer")
		max_results = int(max_raw)
		if max_results < 1 or max_results > 5000:
			return _fail("invalid_argument", "max_results must be between 1 and 5000")
	_ui_truncated = false
	var elements: Array = []
	_collect_ui_elements(scene_root, ".", elements, visible_only, max_results)
	return _ok({"elements": elements, "count": elements.size(), "truncated": _ui_truncated})


func _handle_get_state() -> Dictionary:
	var window_size: Vector2i = DisplayServer.window_get_size()
	var version_info: Dictionary = Engine.get_version_info()
	return _ok({
		"scene_path": _scene_path,
		"pid": OS.get_process_id(),
		"headless": DisplayServer.get_name() == "headless",
		"fps": Engine.get_frames_per_second(),
		"frames_drawn": Engine.get_frames_drawn(),
		"process_frames": Engine.get_process_frames(),
		"physics_frames": Engine.get_physics_frames(),
		"time_scale": Engine.time_scale,
		"paused": paused,
		"window_size": [window_size.x, window_size.y],
		"root_child_count": root.get_child_count(),
		"engine_version": str(version_info.get("string", "")),
	})


func _validate_readonly_expression(expression: String) -> Dictionary:
	if expression.is_empty() or expression.contains(String.chr(0)):
		return _fail("invalid_argument", "expression must be a non-empty string without NUL characters")
	if expression.length() > 4000:
		return _fail("invalid_argument", "expression must be at most 4000 characters")
	if expression.contains("\n") or expression.contains("\r") or expression.contains(";"):
		return _fail("invalid_argument", "expression must be a single expression without ; or newlines")
	var assignment_regex: RegEx = RegEx.new()
	assignment_regex.compile("(^|[^=!<>])=(?!=)")
	if assignment_regex.search(expression) != null:
		return _fail("invalid_argument", "eval_game is read-only and does not allow assignments", "Use a test script or scene editing tools for mutations.")
	var blocked: Array[String] = [
		"+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=",
		"await ", "yield ", "load(", "preload(", "FileAccess", "DirAccess",
		"ResourceLoader", "ResourceSaver", "ProjectSettings", "DisplayServer",
		"RenderingServer", "PhysicsServer", "NavigationServer", "AudioServer",
		"InputMap", "OS.", "Engine.", "Input.", "quit(", "free(", "queue_free",
		"call_deferred", "emit_signal", "connect(", "disconnect(", "change_scene",
		"reload_current_scene", "create_timer", "print(", "printerr(", "push_error",
		"push_warning", "set_", "add_", "remove_", "clear(", "erase(", "append(",
		"insert(", "pop_", "sort(", "shuffle(", "resize(", "assign(",
	]
	for token in blocked:
		if expression.contains(token):
			return _fail("invalid_argument", "eval_game is read-only and blocks token: " + token, "Use a test script or scene editing tools for mutations.")
	return _ok({})


func _is_truthy(value: Variant) -> bool:
	match typeof(value):
		TYPE_NIL:
			return false
		TYPE_BOOL:
			return bool(value)
		TYPE_INT:
			return int(value) != 0
		TYPE_FLOAT:
			return float(value) != 0.0
		TYPE_STRING, TYPE_STRING_NAME:
			return not str(value).is_empty()
		TYPE_ARRAY, TYPE_DICTIONARY:
			return value.size() > 0
		_:
			return true


func _handle_eval(params: Dictionary) -> Dictionary:
	var expression_raw: Variant = params.get("expression", null)
	if typeof(expression_raw) != TYPE_STRING:
		return _fail("invalid_argument", "expression must be a non-empty string")
	var expression_text: String = str(expression_raw)
	var readonly_check: Dictionary = _validate_readonly_expression(expression_text)
	if not readonly_check.get("ok", false):
		return readonly_check
	var lookup: Dictionary = _lookup_scene_node(params.get("node_path", "."))
	if not lookup.get("ok", false):
		return lookup
	var info: Dictionary = lookup.get("result", {})
	var base_node: Node = info.get("node", null) as Node
	var path: String = str(info.get("path", "."))
	var args: Array = []
	var args_raw: Variant = params.get("args", null)
	if args_raw != null:
		if typeof(args_raw) != TYPE_ARRAY:
			return _fail("invalid_argument", "args must be a list")
		args = args_raw
		if args.size() > 100:
			return _fail("invalid_argument", "args must contain at most 100 entries")
	var expression: Expression = Expression.new()
	var parse_error: int = expression.parse(expression_text)
	if parse_error != OK:
		return _fail("invalid_argument", "Invalid expression: " + expression.get_error_text())
	var value: Variant = expression.execute(args, base_node, false, true)
	if expression.has_execute_failed():
		return _fail("godot_error", "Expression failed: " + expression.get_error_text())
	return _ok({
		"expression": expression_text,
		"node_path": path,
		"value": _serialize_value(value),
		"truthy": _is_truthy(value),
	})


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
			return {"type": "Array", "value": items}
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
