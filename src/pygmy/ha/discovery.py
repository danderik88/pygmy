"""MQTT Discovery: the entities Home Assistant creates for a printer and for an AMS."""
import json

from .const import AVAILABILITY, DISCOVERY, DRY_CONTROLS, DRY_MODELS, SPEEDS, light_slug
from .events import EVENT_TYPES

# (object id, pretty name) of the raw report fields exposed as hidden diagnostics.
DIAG_FIELDS = (
    ("mc_print_stage", "mc_print_stage"), ("mc_print_sub_stage", "mc_print_sub_stage"),
    ("mc_print_line_number", "mc_print_line_number"), ("ams_rfid_status", "ams_rfid_status"),
    ("fan_gear", "fan_gear"), ("flag3", "flag3"), ("home_flag", "home_flag"),
    ("online_ahb", "online.ahb"), ("online_rfid", "online.rfid"), ("lifecycle", "lifecycle"),
    ("mess_production_state", "mess_production_state"), ("upload_status", "upload.status"),
    ("upload_progress", "upload.progress"), ("net_conf", "net.conf"), ("queue_sts", "queue_sts"),
    ("queue_number", "queue_number"), ("queue_total", "queue_total"),
)
MORE_SENSORS = (
    ("sensor", "stage", "Stage", {"value_template": "{{ value_json.stage_text }}"}),
    ("sensor", "total_layers", "Total layers", {"value_template": "{{ value_json.total_layers }}"}),
    ("sensor", "speed_percent", "Speed", {"value_template": "{{ value_json.speed_percent }}",
                                           "unit_of_measurement": "%"}),
    ("sensor", "heatbreak_fan", "Heatbreak fan", {"value_template": "{{ value_json.heatbreak_fan }}",
                                                   "unit_of_measurement": "%"}),
    ("sensor", "file_download", "File download", {"value_template": "{{ value_json.file_download }}",
                                                   "unit_of_measurement": "%"}),
    ("sensor", "print_source", "Print source", {"value_template": "{{ value_json.print_source }}"}),
    ("sensor", "pressure_advance", "Pressure advance",
     {"value_template": "{{ value_json.pressure_advance }}", "entity_category": "diagnostic",
      "suggested_display_precision": 4}),
    ("sensor", "nozzle_diameter", "Nozzle diameter",
     {"value_template": "{{ value_json.nozzle_diameter }}", "entity_category": "diagnostic",
      "unit_of_measurement": "mm"}),
    ("sensor", "nozzle_type", "Nozzle type",
     {"value_template": "{{ value_json.nozzle_type }}", "entity_category": "diagnostic"}),
    ("sensor", "wifi_signal", "WiFi signal",
     {"value_template": "{{ value_json.wifi_signal }}", "entity_category": "diagnostic",
      "device_class": "signal_strength", "unit_of_measurement": "dBm"}),
    ("sensor", "active_slot", "Active slot",
     {"value_template": "{{ value_json.active_slot }}", "json_attributes_topic": None,
      "json_attributes_template": "{{ {'ams_serial': value_json.active_slot_serial} | tojson }}"}),
    ("sensor", "external_spool", "External spool",
     {"value_template": "{{ value_json.external_spool.state }}", "json_attributes_topic": None,
      "json_attributes_template": "{{ value_json.external_spool | tojson }}"}),
    ("sensor", "firmware_version", "Firmware version",
     {"value_template": "{{ value_json.firmware_version }}", "entity_category": "diagnostic"}),
)
MORE_BINARY = (
    ("binary_sensor", "sd_card", "SD card",
     {"value_template": "{{ 'ON' if value_json.sd_card else 'OFF' }}", "entity_category": "diagnostic"}),
    ("binary_sensor", "filament_sensor", "Filament sensor",
     {"value_template": "{{ 'ON' if value_json.filament_sensor else 'OFF' }}"}),
    ("binary_sensor", "firmware_update", "Firmware update",
     {"value_template": "{{ 'ON' if value_json.firmware_update else 'OFF' }}", "entity_category": "diagnostic",
      "device_class": "update"}),
    ("binary_sensor", "timelapse", "Timelapse",
     {"value_template": "{{ 'ON' if value_json.timelapse else 'OFF' }}", "entity_category": "diagnostic"}),
    ("binary_sensor", "camera_recording", "Camera recording",
     {"value_template": "{{ 'ON' if value_json.camera_recording else 'OFF' }}", "entity_category": "diagnostic"}),
)
# (component, object id, name, extra config). Values come from the state JSON on pygmy/<alias>/state.
SENSORS = (
    ("sensor", "state", "Status", {"value_template": "{{ value_json.state | lower }}"}),
    ("sensor", "progress", "Progress", {"value_template": "{{ value_json.progress }}", "unit_of_measurement": "%"}),
    ("sensor", "remaining", "Time left", {"value_template": "{{ value_json.remaining_time }}",
                                                "unit_of_measurement": "min", "device_class": "duration"}),
    ("sensor", "layer", "Layer", {"value_template": "{{ value_json.layer_num }}/{{ value_json.total_layers }}"}),
    ("sensor", "file", "Current file", {"value_template": "{{ value_json.subtask_name }}"}),
    ("sensor", "nozzle", "Nozzle", {"value_template": "{{ value_json.nozzle }}", "unit_of_measurement": "°C",
                                    "device_class": "temperature",
                                    "suggested_display_precision": 0}),
    ("sensor", "nozzle_target", "Nozzle target", {"value_template": "{{ value_json.nozzle_target }}",
                                                     "unit_of_measurement": "°C", "device_class": "temperature",
                                    "suggested_display_precision": 0}),
    ("sensor", "bed", "Bed", {"value_template": "{{ value_json.bed }}", "unit_of_measurement": "°C",
                                 "device_class": "temperature",
                                    "suggested_display_precision": 0}),
    ("sensor", "bed_target", "Bed target", {"value_template": "{{ value_json.bed_target }}",
                                                  "unit_of_measurement": "°C", "device_class": "temperature",
                                    "suggested_display_precision": 0}),
    ("sensor", "hms", "HMS errors", {"value_template": "{{ value_json.hms_count }}"}),
    ("sensor", "end_reason", "Print end", {"value_template": "{{ value_json.end_reason }}"}),
    ("sensor", "error", "Error", {"value_template": "{{ value_json.errors or 'none' }}"}),
    ("sensor", "speed", "Speed mode", {"value_template": "{{ {1: 'silent', 2: 'standard', 3: 'sport', 4: 'ludicrous'}"
                                                ".get(value_json.speed_level, 'unknown') }}"}),
    ("sensor", "fan", "Part fan", {"value_template": "{{ value_json.fan }}", "unit_of_measurement": "%"}),
    ("sensor", "fan_aux", "Aux fan", {"value_template": "{{ value_json.fan_aux }}",
                                                 "unit_of_measurement": "%"}),
    ("sensor", "fan_chamber", "Chamber fan", {"value_template": "{{ value_json.fan_chamber }}",
                                                 "unit_of_measurement": "%"}),
    ("sensor", "spaghetti_score", "Spaghetti score", {"value_template": "{{ value_json.spaghetti_score }}"}),
    ("sensor", "spool", "Spool", {"value_template": "{{ value_json.spool_material or 'none' }}",
                                   "json_attributes_topic": None, "json_attributes_template":
                                   "{{ {'color': value_json.spool_color} | tojson }}"}),
    ("sensor", "spaghetti", "Spaghetti", {"value_template": "{{ {'safe': 'ok', 'warning': 'warning', 'failure': 'failure',"
                                          " 'unknown': 'unsure'}.get(value_json.spaghetti, 'off') }}"}),
    ("sensor", "queue", "Queue", {"value_template": "{{ value_json.queue_count }}", "json_attributes_topic": None,
                                  "json_attributes_template": "{{ {'files': value_json.queue_items} | tojson }}"}),
    ("sensor", "ready_files", "Ready to print", {"value_template": "{{ value_json.ready_count }}",
                                                 "json_attributes_topic": None, "json_attributes_template":
                                                 "{{ {'files': value_json.ready_items} | tojson }}"}),
    ("sensor", "print_requests", "Print requests", {"value_template": "{{ value_json.requests_pending }}"}),
    ("binary_sensor", "plate_pending", "Plate needs clearing",
     {"value_template": "{{ 'ON' if value_json.plate_pending else 'OFF' }}", "device_class": "problem"}),
    ("binary_sensor", "connected", "Connected", {"value_template": "{{ 'ON' if value_json.connected else 'OFF' }}",
                                                "device_class": "connectivity"}),
)
BUTTONS = (("pause", "Pause"), ("resume", "Resume"), ("stop", "Stop"), ("plate_cleared", "Plate is clear"),
           ("clear_errors", "Clear errors"), ("dismiss_spaghetti", "Not spaghetti"))


def discovery(alias, name=None, slots=(), units=(), profile=None, lights=(), accessories=(), maker="Bambu Lab"):
    """(topic, config) pairs, published retained so HA rebuilds the entities after a restart.

    slots/units come from the AMS this printer reports right now (e.g. "A1", "A").
    profile is what this printer really has ({"fans": [...], "options": [...]}); None means try everything.
    lights: one entity per light when there is more than one, else the single Light entity.
    accessories: this printer's accessories ({"id", "name"}), one sensor each on the printer's device.
    maker: the device's manufacturer as Home Assistant shows it.
    Entity ids are pygmy_<alias>_*.
    """
    printer_name = name or alias.upper()
    device = {"identifiers": [f"pygmy_{alias}"], "name": printer_name, "manufacturer": maker}

    def ams_device(unit):
        return {"identifiers": [f"pygmy_{alias}_ams_{unit}"], "name": f"{printer_name} AMS {unit}",
                "model": "BMCU", "manufacturer": "BMCU", "via_device": f"pygmy_{alias}"}

    base = {"availability_topic": AVAILABILITY, "device": device}
    fans = None if profile is None else set(profile.get("fans") or ())
    options = None if profile is None else set(profile.get("options") or ())
    chamber = profile is not None and profile.get("chamber_sensor")
    xcam_on = profile is None or "buildplate_marker_detector" in (profile.get("xcam") or ())
    state = f"pygmy/{alias}/state"
    out = []
    for component, obj, name, extra in SENSORS:
        if fans is not None and obj.startswith("fan_") and obj != "fan" and obj[4:] not in fans:
            continue
        cfg = {"name": name, "state_topic": state, **extra}
        if "json_attributes_topic" in cfg:
            cfg["json_attributes_topic"] = state
        out.append((component, obj, cfg))
    for action, name in BUTTONS:
        out.append(("button", action, {"name": name, "command_topic": f"pygmy/{alias}/cmd/{action}", "payload_press": "PRESS"}))
    out.append(("event", "event", {"name": "Alert", "state_topic": f"pygmy/{alias}/event",
                                    "event_types": list(EVENT_TYPES)}))
    if len(lights) > 1:
        for l in lights:
            slug = light_slug(l.get("name"))
            out.append(("light", f"light_{slug}", {
                "name": l.get("label") or l["name"], "state_topic": state,
                "value_template": f"{{{{ value_json.lights[{json.dumps(l['name'])}] }}}}",
                "command_topic": f"pygmy/{alias}/cmd/light_{slug}"}))
    else:
        out.append(("light", "light", {"name": "Light", "state_topic": state,
                                        "state_value_template": "{{ value_json.light }}",
                                        "command_topic": f"pygmy/{alias}/cmd/light"}))
    for slot in slots:
        low = slot.lower()
        out.append(("sensor", f"ams_{low}", {
            "name": f"Slot {slot}", "state_topic": state, "device": ams_device(slot[0]),
            "value_template": f"{{{{ value_json.ams['{slot}'].material if (value_json.ams['{slot}'] is defined"
                              f" and not value_json.ams['{slot}'].empty) else 'empty' }}}}",
            "json_attributes_topic": state,
            "json_attributes_template": f"{{{{ value_json.ams['{slot}'] | tojson }}}}"}))
        out.append(("sensor", f"ams_{low}_remain", {"name": f"Slot {slot} remaining", "state_topic": state,
                                                    "device": ams_device(slot[0]), "unit_of_measurement": "%",
                                                    "value_template": f"{{{{ value_json.ams['{slot}'].remain }}}}"}))
        out.append(("sensor", f"ams_{low}_state", {"name": f"Raw slot {slot} state", "state_topic": state,
                                                    "device": ams_device(slot[0]), "entity_category": "diagnostic",
                                                    "value_template": f"{{{{ value_json.ams['{slot}'].state }}}}"}))
    for unit in units:  # a BMCU unit: no humidity sensor, no RFID reader, so only its slots and raw info.
        out.append(("sensor", f"ams_{unit.lower()}_info", {
            "name": f"Raw AMS {unit} info", "state_topic": state, "device": ams_device(unit),
            "entity_category": "diagnostic",
            "value_template": f"{{{{ value_json.ams_units_details['{unit}'].info }}}}"}))
    if units:
        out.append(("sensor", "ams_status", {"name": "AMS status", "state_topic": state,
                                              "value_template": "{{ value_json.ams_status }}"}))
    out.append(("select", "speed", {
        "name": "Speed", "state_topic": state, "options": list(SPEEDS),
        "value_template": "{{ {1: 'silent', 2: 'standard', 3: 'sport', 4: 'ludicrous'}"
                          ".get(value_json.speed_level, 'unknown') }}",
        "command_topic": f"pygmy/{alias}/cmd/speed"}))
    for obj, action, field, name, fan in (("set_fan_part", "fan_part", "fan", "Set part fan", "part"),
                                          ("set_fan_aux", "fan_aux", "fan_aux", "Set aux fan", "aux"),
                                          ("set_fan_chamber", "fan_chamber", "fan_chamber", "Set chamber fan",
                                           "chamber")):
        if fans is not None and fan not in fans:
            continue
        out.append(("number", obj, {"name": name, "state_topic": state,
                                    "value_template": f"{{{{ value_json.{field} }}}}",
                                    "command_topic": f"pygmy/{alias}/cmd/{action}", "min": 0, "max": 100,
                                    "step": 10, "unit_of_measurement": "%", "mode": "slider"}))
    for key, name in (("auto_recovery", "Step loss recovery"), ("sound_enable", "Printer sounds"),
                      ("filament_tangle_detect", "Tangle detection"),
                      ("pygmy_spaghetti", "Spaghetti alarm (Pygmy)"),
                      ("pygmy_spaghetti_pause", "Pause on spaghetti (Pygmy)")):
        if options is not None and key not in options and not key.startswith("pygmy_"):
            continue
        out.append(("switch", f"opt_{key}", {"name": name, "state_topic": state,
                                             "value_template": f"{{{{ 'ON' if value_json.options.{key} else 'OFF' }}}}",
                                             "command_topic": f"pygmy/{alias}/cmd/opt_{key}",
                                             "payload_on": "ON", "payload_off": "OFF"}))
    for component, obj, name, extra in MORE_SENSORS:
        cfg = {"name": name, "state_topic": state, **extra}
        if "json_attributes_topic" in cfg:
            cfg["json_attributes_topic"] = state
        out.append((component, obj, cfg))
    for component, obj, name, extra in MORE_BINARY:
        out.append((component, obj, {"name": name, "state_topic": state, **extra}))
    if xcam_on:
        out.append(("switch", "plate_detection", {"name": "Build plate detection", "state_topic": state,
                    "value_template": "{{ 'ON' if value_json.plate_detection else 'OFF' }}",
                    "command_topic": f"pygmy/{alias}/cmd/plate_detection",
                    "payload_on": "ON", "payload_off": "OFF"}))
    if chamber:
        out.append(("sensor", "chamber_temp", {"name": "Chamber", "state_topic": state,
                    "unit_of_measurement": "°C", "device_class": "temperature",
                    "value_template": "{{ value_json.chamber_temp }}"}))
        out.append(("binary_sensor", "door", {"name": "Door", "state_topic": state,
                    "device_class": "door", "value_template": "{{ value_json.door }}"}))
    for obj, label in DIAG_FIELDS:
        out.append(("sensor", obj, {"name": f"Raw {label}", "state_topic": state,
                    "entity_category": "diagnostic",
                    "value_template": f"{{{{ value_json.diag.{obj} }}}}"}))
    out.append(("camera", "last_photo", {"name": "Last print", "topic": f"pygmy/{alias}/photo"}))
    for acc in accessories:
        out.append(("sensor", f"acc_{acc['id']}", {
            "name": acc["name"], "state_topic": state,
            "value_template": f"{{{{ ((value_json.accessories or {{}}).get('{acc['id']}') or {{}}).get('state') or 'unknown' }}}}",
            "json_attributes_topic": state,
            "json_attributes_template": f"{{{{ ((value_json.accessories or {{}}).get('{acc['id']}') or {{}}) | tojson }}}}"}))
    # The select carries the speed sensor's state plus control; HA still needs a distinct unique_id.
    unique = {"select/speed": "speed_select"}
    return [(f"{DISCOVERY}/{c}/pygmy_{alias}/{obj}/config",
             {**base, **cfg, "unique_id": f"pygmy_{alias}_{unique.get(f'{c}/{obj}', obj)}",
              "default_entity_id": f"{c}.pygmy_{alias}_{obj}"})
            for c, obj, cfg in out]


def dry_control_topics(serial):
    """The config topics of the entities that start drying, to empty them when the printer cannot."""
    return [f"{DISCOVERY}/{c}/pygmy_ams/{serial.lower()}/{obj}/config" for c, obj in DRY_CONTROLS]


def bmcu_dropped_topics(alias, letter):
    """Config topics of the BMCU entities that no longer exist: an empty payload makes HA remove them."""
    low = letter.lower()
    topics = [f"{DISCOVERY}/sensor/pygmy_{alias}/ams_{low}_{field}/config"
              for field in ("humidity", "humidity_pct", "temp", "dry_time")]
    for n in "1234":
        topics += [f"{DISCOVERY}/button/pygmy_{alias}/read_{low}{n}/config"]
    return topics


def serial_unit_discovery(serial, model, alias, letter, printer_name, ams_drying=True):
    """Discovery for an AMS unit keyed by its serial, following the printer it is plugged into.

    The device is stable across printer moves (entity ids stay), only via_device follows the printer.
    Slot entities are numbered 1..4, not lettered: the state carries the printer-level position.
    """
    s = serial.lower()
    device = {"identifiers": [f"pygmy_ams_{s}"], "name": f"AMS {serial[-4:]}", "model": model,
              "manufacturer": "Bambu Lab", "via_device": f"pygmy_{alias}"}
    base = {"availability_topic": AVAILABILITY, "device": device}
    state = f"pygmy/ams/{s}/state"
    out = []

    def emit(component, obj, cfg):
        cfg["unique_id"] = f"pygmy_ams_{s}_{obj}"
        cfg["default_entity_id"] = f"{component}.pygmy_ams_{s}_{obj}"
        out.append((f"{DISCOVERY}/{component}/pygmy_ams_{s}/{obj}/config", {**base, **cfg}))

    emit("sensor", "printer", {"name": "Printer", "state_topic": state,
                                "value_template": "{{ value_json.printer }}"})
    emit("sensor", "position", {"name": "Position", "state_topic": state,
                                "value_template": "{{ value_json.position }}"})
    emit("sensor", "humidity", {"name": "Humidity", "state_topic": state,
                                "value_template": "{{ value_json.humidity }}"})
    emit("sensor", "humidity_pct", {"name": "Humidity %", "state_topic": state,
                                    "value_template": "{{ value_json.humidity_pct }}",
                                    "unit_of_measurement": "%"})
    emit("sensor", "temp", {"name": "Temperature", "state_topic": state,
                            "value_template": "{{ value_json.temp }}", "unit_of_measurement": "°C",
                            "device_class": "temperature"})
    emit("sensor", "dry_time", {"name": "Drying time left", "state_topic": state,
                                "value_template": "{{ value_json.dry_time }}",
                                "unit_of_measurement": "min"})
    if model in DRY_MODELS:
        emit("binary_sensor", "drying", {"name": "Drying", "state_topic": state,
                                         "value_template": "{{ 'ON' if value_json.drying else 'OFF' }}",
                                         "device_class": "heat"})
        emit("sensor", "dry_target", {"name": "Drying target", "state_topic": state,
                                      "value_template": "{{ value_json.dry_target }}",
                                      "unit_of_measurement": "°C", "device_class": "temperature",
                                      "suggested_display_precision": 0})
    if model in DRY_MODELS and ams_drying:  # the printer must be able to start it too, not just the AMS
        emit("number", "dry_temp", {"name": "Drying temperature", "state_topic": state,
                                    "value_template": "{{ value_json.dry_temp }}",
                                    "command_topic": f"pygmy/ams/{s}/cmd/dry_temp",
                                    "min": 45, "max": DRY_MODELS[model], "step": 5, "mode": "box",
                                    "unit_of_measurement": "°C"})
        emit("number", "dry_hours", {"name": "Drying hours", "state_topic": state,
                                     "value_template": "{{ value_json.dry_hours }}",
                                     "command_topic": f"pygmy/ams/{s}/cmd/dry_hours",
                                     "min": 1, "max": 24, "step": 1, "mode": "box"})
        emit("button", "dry_start", {"name": "Start drying",
                                     "command_topic": f"pygmy/ams/{s}/cmd/dry_start", "payload_press": "PRESS"})
        emit("button", "dry_stop", {"name": "Stop drying",
                                    "command_topic": f"pygmy/ams/{s}/cmd/dry_stop", "payload_press": "PRESS"})
    emit("sensor", "info", {"name": "Raw AMS info", "state_topic": state,
                            "value_template": "{{ value_json.info }}", "entity_category": "diagnostic"})
    for n in range(1, 5):
        slot = f"slot_{n}"
        emit("sensor", slot, {"name": f"Slot {n}", "state_topic": state,
             "value_template": f"{{{{ value_json.{slot}.material if (value_json.{slot} is defined"
                               f" and not value_json.{slot}.empty) else 'empty' }}}}",
             "json_attributes_topic": state,
             "json_attributes_template": f"{{{{ value_json.{slot} | tojson }}}}"})
        emit("sensor", f"{slot}_remain", {"name": f"Slot {n} remaining", "state_topic": state,
             "value_template": f"{{{{ value_json.{slot}.remain }}}}", "unit_of_measurement": "%"})
        emit("button", f"read_{n}", {"name": f"Re-read filament {n}",
             "command_topic": f"pygmy/ams/{s}/cmd/read_{n}", "payload_press": "PRESS"})
        emit("sensor", f"raw_slot_{n}_state", {"name": f"Raw slot {n} state", "state_topic": state,
             "value_template": f"{{{{ value_json.{slot}.state }}}}", "entity_category": "diagnostic"})
    return out
