extends SceneTree

var _root_path: String = "res://tests"
var _filter: String = ""


func _initialize() -> void:
	_parse_args()
	_run.call_deferred()


func _parse_args() -> void:
	var args: PackedStringArray = OS.get_cmdline_user_args()
	var index: int = 0
	while index < args.size():
		var arg: String = args[index]
		if arg == "--root" and index + 1 < args.size():
			_root_path = args[index + 1]
			index += 2
		elif arg == "--filter" and index + 1 < args.size():
			_filter = args[index + 1]
			index += 2
		else:
			index += 1


func _run() -> void:
	var files: Array[String] = []
	_collect_files(_root_path, files)
	files.sort()
	var suites: Array = []
	var failed_count: int = 0
	var test_count: int = 0
	for script_path in files:
		var suite: Dictionary = _run_suite(script_path)
		if suite.is_empty():
			continue
		var tests: Array = suite.get("tests", [])
		for test in tests:
			test_count += 1
			if str(test.get("status", "")) != "passed":
				failed_count += 1
		suites.append(suite)
	var payload: Dictionary = {
		"suites": suites,
		"total": test_count,
		"failed": failed_count,
		"passed": test_count - failed_count,
	}
	print("GDMCP_TEST_RESULT:" + JSON.stringify(payload))
	quit(1 if failed_count > 0 else 0)


func _collect_files(path: String, out: Array[String]) -> void:
	var dir: DirAccess = DirAccess.open(path)
	if dir == null:
		return
	dir.list_dir_begin()
	var name: String = dir.get_next()
	while not name.is_empty():
		if not name.begins_with("."):
			var full_path: String = path.path_join(name)
			if dir.current_is_dir():
				_collect_files(full_path, out)
			elif name.ends_with(".gd"):
				out.append(full_path)
		name = dir.get_next()
	dir.list_dir_end()


func _take_failures(instance: Object) -> Array[String]:
	var result: Array[String] = []
	if instance.has_method("get_failures"):
		var raw: Variant = instance.call("get_failures")
		if raw is Array:
			var items: Array = raw
			for item in items:
				result.append(str(item))
		if instance.has_method("reset_failures"):
			instance.call("reset_failures")
	return result


func _call_optional(instance: Object, method_name: String) -> void:
	if instance.has_method(method_name):
		instance.call(method_name)


func _run_suite(script_path: String) -> Dictionary:
	var loaded: Resource = load(script_path)
	if loaded == null or not (loaded is GDScript):
		return {
			"path": script_path,
			"tests": [{
				"name": "load",
				"status": "failed",
				"failures": ["Failed to load test script"],
				"duration_ms": 0.0,
			}],
		}
	var script: GDScript = loaded
	if not script.can_instantiate():
		return {
			"path": script_path,
			"tests": [{
				"name": "load",
				"status": "failed",
				"failures": ["Test script cannot be instantiated"],
				"duration_ms": 0.0,
			}],
		}
	var instance: Variant = script.new()
	if instance == null:
		return {}
	if instance is SceneTree:
		return {}
	if instance is Node:
		var node_instance: Node = instance as Node
		node_instance.free()
		return {}
	if not (instance is RefCounted):
		return {}
	var suite_object: Object = instance as Object
	var test_names: Array[String] = []
	for method in suite_object.get_method_list():
		var method_name: String = str(method.get("name", ""))
		if method_name.begins_with("test_"):
			test_names.append(method_name)
	test_names.sort()
	if test_names.is_empty():
		return {}
	var selected: Array[String] = []
	var filter_lower: String = _filter.to_lower()
	for test_name in test_names:
		if filter_lower.is_empty() or test_name.to_lower().contains(filter_lower) or script_path.to_lower().contains(filter_lower):
			selected.append(test_name)
	if selected.is_empty():
		return {}
	var tests: Array = []
	_call_optional(suite_object, "setup_suite")
	var suite_failures: Array[String] = _take_failures(suite_object)
	if not suite_failures.is_empty():
		tests.append({
			"name": "setup_suite",
			"status": "failed",
			"failures": suite_failures,
			"duration_ms": 0.0,
		})
	else:
		for test_name in selected:
			var start_usec: int = Time.get_ticks_usec()
			_call_optional(suite_object, "setup")
			suite_object.call(test_name)
			_call_optional(suite_object, "teardown")
			var duration_ms: float = float(Time.get_ticks_usec() - start_usec) / 1000.0
			var failures: Array[String] = _take_failures(suite_object)
			tests.append({
				"name": test_name,
				"status": "passed" if failures.is_empty() else "failed",
				"failures": failures,
				"duration_ms": duration_ms,
			})
		_call_optional(suite_object, "teardown_suite")
		var teardown_failures: Array[String] = _take_failures(suite_object)
		if not teardown_failures.is_empty():
			tests.append({
				"name": "teardown_suite",
				"status": "failed",
				"failures": teardown_failures,
				"duration_ms": 0.0,
			})
	return {"path": script_path, "tests": tests}
