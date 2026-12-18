extends RefCounted

var _failures: Array[String] = []


func reset_failures() -> void:
	_failures.clear()


func get_failures() -> Array[String]:
	return _failures.duplicate()


func fail(message: String) -> void:
	_failures.append(message)


func assert_true(condition: bool, message: String = "") -> void:
	if not condition:
		fail(message if not message.is_empty() else "Expected condition to be true")


func assert_false(condition: bool, message: String = "") -> void:
	if condition:
		fail(message if not message.is_empty() else "Expected condition to be false")


func assert_eq(actual: Variant, expected: Variant, message: String = "") -> void:
	if actual != expected:
		fail("%s (actual=%s expected=%s)" % [message if not message.is_empty() else "Values differ", str(actual), str(expected)])


func assert_ne(actual: Variant, expected: Variant, message: String = "") -> void:
	if actual == expected:
		fail("%s (both=%s)" % [message if not message.is_empty() else "Values should differ", str(actual)])


func assert_null(value: Variant, message: String = "") -> void:
	if value != null:
		fail("%s (actual=%s)" % [message if not message.is_empty() else "Expected null", str(value)])


func assert_not_null(value: Variant, message: String = "") -> void:
	if value == null:
		fail(message if not message.is_empty() else "Expected non-null value")


func assert_contains(container: Variant, item: Variant, message: String = "") -> void:
	var found: bool = false
	if container is String:
		found = str(container).contains(str(item))
	elif container is Dictionary:
		var mapping: Dictionary = container
		found = mapping.has(item)
	elif container is Array:
		var items: Array = container
		found = items.has(item)
	else:
		found = str(container).contains(str(item))
	if not found:
		fail("%s (%s does not contain %s)" % [message if not message.is_empty() else "Container does not contain item", str(container), str(item)])


func assert_gt(actual: float, expected: float, message: String = "") -> void:
	if not (actual > expected):
		fail("%s (actual=%s expected > %s)" % [message if not message.is_empty() else "Expected greater value", str(actual), str(expected)])


func assert_lt(actual: float, expected: float, message: String = "") -> void:
	if not (actual < expected):
		fail("%s (actual=%s expected < %s)" % [message if not message.is_empty() else "Expected smaller value", str(actual), str(expected)])
