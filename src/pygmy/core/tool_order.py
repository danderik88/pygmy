"""The order of the tool tables. TOOL_ORDER is what tools/list sends, so clients see it: do not shuffle it.

A new tool needs no entry here: it goes after these, in the order the functions are declared.
"""

TOOL_ORDER = (
    "status", "list_printers", "orca_cloud", "printer_info", "camera_snapshot", "plate_photo", "hms_diagnose",
    "error_log", "plate_cleared", "set_light", "pause", "resume", "ignore", "prepare_stop", "confirm_stop",
    "set_temperature", "prepare_temperature", "confirm_temperature", "prepare_print_start", "prepare_reprint",
    "confirm_print_start", "prepare_home", "confirm_home", "move", "prepare_move", "confirm_move", "jog",
    "home", "motors_off", "recheck", "set_print_speed", "set_fan", "set_detector", "set_print_option",
    "clear_errors", "dismiss_spaghetti", "print_objects", "prepare_skip_objects", "confirm_skip_objects",
    "prepare_calibration", "confirm_calibration", "prepare_answer", "confirm_answer", "prepare_load_filament",
    "confirm_load_filament", "prepare_unload_filament", "confirm_unload_filament", "set_nozzle", "set_spool",
    "read_filament", "ams_dry", "set_plate", "delete_file", "rename_file", "ready_files", "queue_add",
    "queue_remove", "printer_files", "queue_list", "request_print", "slice_request", "print_requests",
    "reply_request", "cancel_request", "prepare_gcode", "confirm_gcode",
)

APP_TOOL_ORDER = (
    "discover_printers", "plate_preview", "file_preview", "printer_file_thumb", "print_preview",
    "add_printer", "identify_printer", "rename_printer", "orca_profiles", "orca_cloud", "studio_presets",
    "set_access_code", "remove_printer", "set_expert", "set_ha_share", "set_auto_off", "accessory_entities",
    "accessory_add", "accessory_rename", "accessory_remove", "accessory_link", "accessory_command",
    "camera_urls", "camera_webrtc", "ams_dry", "notify_get", "notify_set", "push_subscribe", "push_remove",
    "notify_test", "ha_mqtt_get", "ha_mqtt_set", "pair_requests", "pair_answer", "device_list", "device_add",
    "device_remove", "device_cancel",
)
