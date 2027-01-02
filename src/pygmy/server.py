#!/usr/bin/env python3
"""Pygmy: the phone app and the MCP server for Bambu Lab and Klipper printers on the LAN. JSON-RPC over HTTP, stdlib only.

This file builds the App and the tables of tools and starts it: `python3 server.py`. The startup is in `core/runtime.py`.
Commands exist only with PYGMY_MCP_CONTROL=1. Each one has a state precondition and an observed outcome; an unclear
outcome locks the printer until `recheck` (`core/commands.py`).
"""
# ponytail: no MCP SDK, these tools need neither SSE nor sessions; adopt it if streaming is ever needed.
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # Sibling modules, on the CT and in tests.
import announce  # noqa: E402
from core import commands, db, lookup, runtime, schema, settings  # noqa: E402
from core.context import App  # noqa: E402
from core.registry import Registry, bind  # noqa: E402
from core.tool_order import APP_TOOL_ORDER, TOOL_ORDER  # noqa: E402
from ha import bridge as ha_bridge  # noqa: E402
from pygmy_http import handler, rpc  # noqa: E402
from tools import (  # noqa: E402
    accessories, camera as camera_tools, devices as device_tools, filament, files, motion, options, orca, power, print_send, print_start,
    printers, requests, spaghetti as spaghetti_tools, status,
)

APP = App(announcer=announce.Announcer())  # the single owner of the shared state
APP.acc = accessories.AccessoryLink(APP)


def _current_app():
    """Looked up at each call, because the test kit swaps APP."""
    return APP


# Every area with tools. Each tool registered itself with @registry.tool(...) in its module.
AREAS = (accessories, camera_tools, device_tools, filament, files, ha_bridge, motion, options, orca, power, print_start, printers, requests,
         spaghetti_tools, status)
REGISTRY = Registry()
for _area in AREAS:
    REGISTRY.include(_area.registry, _current_app)
APP.tools, APP.app_tools = REGISTRY.build_tables(TOOL_ORDER, APP_TOOL_ORDER)


class Handler(handler.Handler):
    """The main listener."""
    get_app = staticmethod(_current_app)


class StreamOnlyHandler(handler.StreamOnlyHandler):
    """The LAN and loopback listener."""
    get_app = staticmethod(_current_app)


def main():
    runtime.main(APP, Handler, StreamOnlyHandler)


# --- Old names, for the tests only ---
# Before the split everything was `server.<name>`, and many tests still say so. Nothing in src/ may use these names.
# New tests import the module that owns the function and pass it the App; when the last test stops using a name, delete it here.

import accessory_views, errors, moonraker_link, threemf  # noqa: E401,E402
import camera, fetch, ftps, go2rtc, library, notify, onboard, preview, slicer  # noqa: E401,E402,F401
import motion as motion_math  # noqa: E402
from ha import text as ha_text  # noqa: E402

# App fields, read from the current APP: `server.DB` is `server.APP.db`. Read only: set the field on the App.
OLD_STATE = """
    APP_CALL APP_TOOLS AXES CFG DB FEEDS LAST_STATE LINKS OBJECTS_CACHE PHOTOS PREVIEWS PRINTER_FILES SKIPPED TOOLS WATCHES"""

# Functions that take the App first, called without it: `server.execute(alias, ...)`.
OLD_BOUND = (
    (camera_tools, """
        feed_of latest_frame plate_rules set_light shot_parts tool_camera_webrtc tool_plate_photo tool_set_light with_light"""),
    (commands, """
        assert_unlocked check_temperature consume_token execute issue_token load_profile peek_token run_direct send_command
        wait_for_outcome"""),
    (db, "migrate_blobs open_db"),
    (device_tools, "start_notify"),
    (filament, """
        catalog_name check_compatible chosen_feed load_upload name_slots pick_slot plate_mismatch plate_type printer_filaments
        slot_filament spool_entries spool_profiles spool_sheet stored_spool token_filaments tool_ams_dry tool_read_filament
        tool_set_nozzle tool_set_plate tool_set_spool tool_studio_presets upload_color upload_filaments"""),
    (files, """
        bambu_preview finish_print ftps_lock history_file_ids history_file_ints invalidate_printer_files print_history
        reachable_file_ids record_print tool_file_preview tool_print_objects tool_print_preview tool_printer_file_thumb
        tool_printer_files"""),
    (ha_bridge, """
        ha_action ha_mode ha_mqtt_get ha_mqtt_set ha_shared ha_snapshot ha_status instance_id on_ha_mode start_ha
        tool_set_ha_share"""),
    (motion, """
        axes_of motion_measured motion_ready tool_confirm_home tool_confirm_move tool_home tool_jog tool_motors_off tool_move
        tool_prepare_home tool_prepare_move"""),
    (options, """
        flow_cali flow_cali_shown start_photo_on tool_clear_errors tool_confirm_answer tool_confirm_calibration
        tool_confirm_load_filament tool_confirm_skip_objects tool_confirm_stop tool_confirm_unload_filament tool_prepare_answer
        tool_prepare_calibration tool_prepare_load_filament tool_prepare_skip_objects tool_prepare_stop
        tool_prepare_unload_filament tool_set_detector tool_set_fan tool_set_print_option tool_set_print_speed"""),
    (orca, "apply_default_process orca_cloud_sync tool_orca_cloud"),
    (print_send, "send_reprint start_not_seen_note"),
    (print_start, """
        plate_clear_pending plate_state set_plate_pending tool_confirm_print_start tool_plate_cleared tool_prepare_print_start
        tool_prepare_reprint track_plate"""),
    (printers, """
        add_link cam_orientation drop_link envelope_name_of envelope_of learn_profile start_links tool_camera_urls
        tool_list_printers tool_remove_printer tool_set_expert"""),
    (requests, """
        klipper_filaments queued_file_ids reset_stuck_slices slice_once slice_worker tool_cancel_request tool_confirm_gcode
        tool_delete_file tool_model_delete tool_model_list tool_model_rename tool_model_use tool_prepare_gcode
        tool_print_requests tool_queue_add tool_queue_list tool_queue_remove tool_ready_files tool_recheck
        tool_rename_file tool_reply_request tool_request_print tool_slice_request upload_file upload_model wake_orca"""),
    (rpc, "call_tool dispatch visible_tools"),
    (spaghetti_tools, "note_spaghetti spaghetti_pause_on spaghetti_watch_on"),
    (status, """
        attention chamber_reading pygmy_lists status_dict tool_error_log tool_printer_info tool_status"""),
)

# The same object under its old name.
OLD_PLAIN = (
    (accessories, "AccessoryLink"),
    (accessory_views, "ACC_ACTIONS DRY_PROFILES KINDS dry_profile dryer_suggest dryer_text"),
    (camera_tools, "PLATE_RULES"),
    (commands, "UNKNOWN blocked_reason"),
    (db, "LockedDB SCHEMA"),
    (errors, "ToolError"),
    (filament, """
        feed_for file_fits multi_feed multi_feed_tuple slot_index slots_feed studio_entries user_spool_entries"""),
    (files, "bed_of_printer prune_thumbs thumbs_dir"),
    (ha_text, "ITALIAN_WORDS ha_english"),
    (moonraker_link, "MoonrakerLink"),
    (motion_math, "ENVELOPES MODEL_ENVELOPE MOTION_BLOCKED crosses plan_move"),
    (options, "external_loaded filament_change"),
    (orca, "cfg_machine_of cloud_bundle_path load_cloud_bundle user_presets_for"),
    (print_send, "start_klipper"),
    (printers, "store_path"),
    (schema, "CONFIRM_RULE"),
    (settings, "env_public_url"),
    (spaghetti_tools, "test_frame"),
    (status, "HANDS_ON_HMS STATUS_FIELDS hms_handling"),
    (threemf, """
        OBJECTS_MISMATCH filaments_of inspect_3mf plate_map plate_place plate_png sliced_plate"""),
)

for _module, _names in OLD_BOUND:
    globals().update({_name: bind(getattr(_module, _name), _current_app) for _name in _names.split()})
for _module, _names in OLD_PLAIN:
    globals().update({_name: getattr(_module, _name) for _name in _names.split()})


def alias_of(pid):
    return lookup.alias_of(APP.cfg["printers"], pid)


def read_status(alias):
    return lookup.read_status(APP.links, alias)


def __getattr__(name):
    if name in OLD_STATE.split():
        return getattr(APP, name.lower())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


if __name__ == "__main__":
    main()
