extends SceneTree


func _initialize() -> void:
	var count: int = 1
	var args: PackedStringArray = OS.get_cmdline_user_args()
	if args.size() > 0:
		count = int(args[0])
	if count < 0 or count > 100000:
		printerr("gdmcp uid helper: invalid count")
		quit(2)
		return
	var ids: Array[String] = []
	for index in count:
		ids.append(ResourceUID.id_to_text(ResourceUID.create_id()))
	print("GDMCP_UIDS:" + JSON.stringify(ids))
	quit(0)
