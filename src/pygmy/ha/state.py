"""Turn the status tool's answer into the flat values Home Assistant templates read."""
try:  # imported as pygmy.ha.X (tests), or as ha.X with src/pygmy on sys.path (server)
    from .. import onboard
except ImportError:  # `ha` is the top package there
    import onboard

# Bambu stg_cur codes (the same map the app uses, src/pygmy/app.html).
STAGE = {1: "Auto bed leveling", 2: "Heating bed", 3: "Sweeping XY mech mode", 4: "Changing filament",
         5: "Paused", 6: "Paused: filament runout", 7: "Heating nozzle", 8: "Calibrating extrusion",
         9: "Scanning bed surface", 10: "Inspecting first layer", 11: "Identifying build plate",
         12: "Calibrating lidar", 13: "Homing", 14: "Cleaning nozzle", 15: "Checking extruder temperature",
         16: "Paused by user", 17: "Paused: front cover falling", 18: "Calibrating lidar",
         19: "Calibrating extrusion flow", 20: "Paused: nozzle temperature fault", 21: "Paused: bed temperature fault",
         22: "Unloading filament", 23: "Paused: skipped step", 24: "Loading filament",
         25: "Calibrating motor noise", 26: "Paused: AMS lost", 27: "Paused: heatbreak fan", 29: "Cooling chamber",
         30: "Paused by G-code", 31: "Motor noise showoff", 32: "Paused: nozzle covered",
         34: "Paused: first layer error", 35: "Paused: nozzle clog"}
CANCELED = 0x0300400C


def stage_text(stage):
    """The printer's current step as text: idle for 255/-1, unknown numbers as 'stage N'."""
    if stage in (255, -1):
        return "idle"
    if stage in STAGE:
        return STAGE[stage]
    return f"stage {stage}" if stage is not None else None


def active_slot(tray):
    """'255' -> none, '254' -> external, else the AMS slot name (e.g. 5 -> B2, 512 -> HT1)."""
    if tray == 255:
        return "none"
    if tray == 254:
        return "external"
    if tray is None:
        return None
    return onboard.slot_name(tray // 4, tray % 4)


def ams_status_text(value):
    """The AMS status byte's high nibble as text, per the community protocol notes."""
    if value is None:
        return None
    main = (value >> 8) & 0xFF
    return {0: "idle", 1: "filament change", 2: "RFID reading", 3: "assist", 4: "calibration",
            0x10: "self check", 0x20: "debug"}.get(main, f"status {main}")


def flat_state(status):
    """The status tool's dict, flattened for value templates."""
    temps = status.get("temperatures") or {}
    keys = ("connected", "state", "progress", "remaining_time", "layer_num", "total_layers",
            "subtask_name", "speed_level", "hms_count")
    flat = {key: status.get(key) for key in keys}
    flat.update({key: temps.get(key) for key in ("nozzle", "nozzle_target", "bed", "bed_target")})
    flat["light"] = "ON" if status.get("chamber_light") else "OFF"
    flat["lights"] = {l.get("name"): "ON" if l.get("on") else "OFF"
                      for l in status.get("lights") or [] if l.get("name")}
    fans = status.get("fans") or {}
    flat["fan"] = fans.get("part")
    flat["fan_aux"], flat["fan_chamber"] = fans.get("aux"), fans.get("chamber")
    # ponytail: no door sensor: only X1, P2S and H2D have one (A1 has no door, P1 always says closed). Add it per model then.
    flat["plate_pending"] = bool(status.get("awaiting_plate_clear"))
    flat["spaghetti"] = (status.get("spaghetti") or {}).get("verdict")
    flat["spaghetti_score"] = (status.get("spaghetti") or {}).get("score")
    flat["spaghetti_paused"] = (status.get("spaghetti") or {}).get("paused")
    flat["options"] = dict(status.get("options") or {})
    flat["accessories"] = {a["id"]: {"state": a.get("state"), "entity_id": a.get("entity_id"),
                                     "current_temperature": a.get("current"), "temperature": a.get("target")}
                           for a in status.get("accessories") or [] if a.get("id")}
    for key, names in (("queue", status.get("queue_files") or []), ("ready", status.get("ready_files") or [])):
        flat[f"{key}_count"], flat[f"{key}_items"] = len(names), list(names[:20])
    flat["requests_pending"] = status.get("requests_pending") or 0
    flat["ams"], flat["ams_humidity"] = {}, {}
    for unit in status.get("ams_units") or []:
        humidity = unit.get("humidity")
        flat["ams_humidity"][unit.get("unit")] = ("EDCBA"[humidity - 1]
                                                  if type(humidity) is int and 1 <= humidity <= 5 else None)
        for slot in unit.get("slots") or []:
            if not slot.get("slot"):
                continue
            color = str(slot.get("color") or "")[:6]
            flat["ams"][slot["slot"]] = {"material": slot.get("material"), "name": slot.get("name"),
                                         "color": f"#{color}" if color else None, "remain": slot.get("remain"),
                                         "active": bool(slot.get("active")), "empty": bool(slot.get("empty")),
                                         "profile_id": slot.get("profile_id")}
    # Errors that need someone, minus the filament prompts the printer handles with the user at it.
    flat["alarm"] = next((a.get("description") or "error" for a in status.get("attention") or []
                          if isinstance(a, dict) and a.get("handling") not in ("persona", "notifica")), None)
    spool = status.get("spool") or {}
    color = str(spool.get("color") or "")[:6]
    flat["spool_material"], flat["spool_color"] = spool.get("material"), f"#{color}" if color else None
    # FAILED covers both: a user cancel leaves print_error 0300400C.
    failed = str(status.get("state") or "").upper() == "FAILED"
    flat["end_reason"] = ("stopped" if status.get("print_error") == CANCELED else "failed") if failed else "none"
    # HA state is capped at 255 chars.
    flat["errors"] = "; ".join(str(a.get("description") or a.get("message") or a) if isinstance(a, dict) else str(a)
                               for a in status.get("attention") or [])[:250]
    flat["stage_text"] = stage_text(status.get("stage"))
    flat["speed_percent"] = status.get("speed_percent")
    flat["heatbreak_fan"] = status.get("heatbreak_fan")
    flat["file_download"] = status.get("prepare_percent")
    flat["print_source"] = status.get("print_source")
    flat["pressure_advance"] = status.get("pressure_advance")
    flat["nozzle_diameter"] = status.get("nozzle_diameter")
    flat["nozzle_type"] = status.get("nozzle_type")
    flat["wifi_signal"] = status.get("wifi_signal")
    flat["sd_card"] = status.get("sd_card")
    flat["filament_sensor"] = status.get("filament_sensor")
    flat["active_slot"] = active_slot(status.get("tray_now"))
    active_serial = None
    if flat["active_slot"] not in (None, "none", "external"):
        for unit in status.get("ams_units") or []:
            if unit.get("unit") == flat["active_slot"][0]:
                active_serial = unit.get("serial")
                break
    flat["active_slot_serial"] = active_serial
    flat["ams_status"] = ams_status_text(status.get("ams_status"))
    flat["firmware_update"] = status.get("firmware_update")
    flat["timelapse"] = status.get("timelapse")
    flat["camera_recording"] = status.get("camera_recording")
    flat["plate_detection"] = status.get("plate_detection")
    flat["firmware_version"] = status.get("firmware_version")
    flat["diag"] = status.get("diagnostics") or {}
    flat["external_spool"] = status.get("external_spool") or {}
    if "chamber_temp" in status:
        flat["chamber_temp"] = status["chamber_temp"]
    if "door" in status:
        flat["door"] = status["door"]
    flat["ams_units_details"] = {}
    slot_extras = {}
    for unit in status.get("ams_units") or []:
        u = unit.get("unit")
        flat["ams_units_details"][u] = {"temp": unit.get("temp"), "humidity_raw": unit.get("humidity_raw"),
                                        "dry_time": unit.get("dry_time"), "info": unit.get("info")}
        for slot in unit.get("slots") or []:
            if slot.get("slot"):
                slot_extras[slot["slot"]] = slot
    for slot, entry in flat["ams"].items():
        src = slot_extras.get(slot) or {}
        for key in ("nozzle_temp_min", "nozzle_temp_max", "drying_temp", "drying_hours", "state"):
            if key in src:
                entry[key] = src[key]
    return flat
