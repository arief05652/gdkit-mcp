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
