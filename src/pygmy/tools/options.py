"""Options and maintenance of a printer: temperatures, speed, fans, detectors, Pygmy's own switches, stop, skip objects,
calibration, answers to a printer prompt, load and unload of the external spool.

Tokens, idempotency and locks are in `core/commands.py`: its `execute` and `run_direct` send.
"""
import json
import re
import sqlite3

from core import commands, settings
from core.lookup import is_bambu, link_of, printer_id, read_status
from core.registry import Registry
from core.schema import CONFIRM_RULE, KEY, SKIP_SCHEMA, TEMP, TOKEN, as_text, image_content, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink, SPEED_PERCENT
from motion import parked
from printer_link import PUSHALL, build_command, supports_flow_cali, with_sequence
from threemf import OBJECTS_MISMATCH
from tools.camera import plate_shot
from tools.filament import NO_FILAMENT_TRAY
from tools.files import read_objects
from tools.printers import app_names_models

registry = Registry()


# --- Pygmy's own switches, kept in the settings table ---

def start_photo_on(app, alias):
    """Plate photo in the print-start confirmation, per printer; on by default."""
    return settings.switch_on(app.db, alias, "pygmy_start_photo")


FLOW_CALI_MODES = ("auto", "on", "off")


def flow_cali(app, alias):
    """Flow Dynamics Calibration at print start; on unless the user chose otherwise in the app."""
    try:
        row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='pygmy_flow_cali'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):  # no database (status read in tests): the default applies
        return "on"
    return row[0] if row and row[0] in FLOW_CALI_MODES else "on"


def flow_cali_shown(app, alias, raw):
    """The firmware flag is not enough: the P1 start gcode has no flow calibration step at all."""
    try:
        model = str(commands.load_profile(app, alias).get("model") or "")
    except ToolError:
        model = ""
    return is_bambu(app.links, alias) and supports_flow_cali(raw) and not model.startswith("P1")


# --- Pause, resume, ignore, stop and temperatures ---

registry.tool("pause", "Mette in pausa la stampa e verifica lo stato.", schema(**KEY), control=True)(commands.simple_command("pause"))
registry.tool("resume", "Riprende una stampa in pausa e verifica lo stato.", schema(**KEY), control=True)(commands.simple_command("resume"))


@registry.tool("ignore",
      "Ignores the warning the print is paused on (e.g. build plate not detected) and lets the print continue, like Resume.",
      schema(**KEY),
      control=True)
def tool_ignore(app, args):
    """Bambu only, checked in execute: no profile can enable it on Klipper."""
    printer_id(app.cfg["printers"], args)
    return commands.command_reply(commands.execute(app, args["printer"], "ignore", {}, args.get("idempotency_key")))


@registry.tool("prepare_stop", "Prepara lo stop, irreversibile." + CONFIRM_RULE, schema(), control=True)
def tool_prepare_stop(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    commands.require_support(app, alias, "stop")
    with app.command_lock:
        commands.assert_unlocked(app, alias, "stop")
        raw = read_status(app.links, alias)
        reason = commands.blocked_reason("stop", raw)
        if reason:
            raise ToolError(f"stop su {alias}: {reason}")
        summary = f"Stop della stampa '{raw.get('subtask_name')}' su {alias}, al {raw.get('progress')}%. Irreversibile."
        return commands.issue_token(app, alias, "stop", {}, summary)


@registry.tool("confirm_stop",
               "Esegue lo stop preparato, dopo il si' dell'utente.",
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_stop(app, args):
    printer_id(app.cfg["printers"], args)
    app.axes.pop(args["printer"], None)
    commands.require_support(app, args["printer"], "stop")
    return commands.command_reply(commands.execute(app, args["printer"], "stop", None, args.get("idempotency_key"), token=args.get("token")))


@registry.tool("set_temperature",
               "Imposta una temperatura entro la soglia del profilo.",
               schema(**TEMP, **KEY),
               control=True)
def tool_set_temperature(app, args):
    printer_id(app.cfg["printers"], args)
    alias, heater, target = args["printer"], args.get("heater"), args.get("target")
    if target > commands.check_temperature(app, alias, heater, target):
        raise ToolError("Sopra la soglia del profilo: usa prepare_temperature e chiedi conferma all'utente")
    params = {"heater": heater, "target": target}
    return commands.command_reply(commands.execute(app, alias, "temperature", params, args.get("idempotency_key")))


@registry.tool("prepare_temperature",
               "Prepara una temperatura sopra soglia." + CONFIRM_RULE,
               schema(**TEMP),
               control=True)
def tool_prepare_temperature(app, args):
    printer_id(app.cfg["printers"], args)
    alias, heater, target = args["printer"], args.get("heater"), args.get("target")
    commands.check_temperature(app, alias, heater, target)
    with app.command_lock:
        commands.assert_unlocked(app, alias)
        reason = commands.blocked_reason("temperature", read_status(app.links, alias))
        if reason:
            raise ToolError(f"temperatura su {alias}: {reason}")
        return commands.issue_token(app, alias, "temperature", {"heater": heater, "target": target}, f"{heater} di {alias} a {target} gradi.")


@registry.tool("confirm_temperature",
               "Applica la temperatura preparata, dopo il si' dell'utente.",
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_temperature(app, args):
    printer_id(app.cfg["printers"], args)
    return commands.command_reply(commands.execute(app, args["printer"], "temperature", None, args.get("idempotency_key"), token=args.get("token")))


# --- Speed, fans, detectors, print options ---

SPEED_LEVELS = (1, 2, 3, 4)
FAN_INDEX = {"part": 1, "aux": 2, "chamber": 3}
DETECTOR_MODULES = (
    "spaghetti_detector", "first_layer_inspector", "printing_monitor",
    "buildplate_marker_detector", "allow_skip_parts", "pileup_detector",
    "clump_detector", "airprint_detector",
)
SENSITIVITIES = ("low", "medium", "high")
PRINT_OPTIONS = ("auto_recovery", "air_print_detect", "filament_tangle_detect",
                 "nozzle_blob_detect", "sound_enable")


@registry.tool("set_print_speed",
               "Imposta la velocita' di stampa da 1 a 4. Solo durante una stampa o in pausa.",
               schema(level={"type": "integer", "description": "Velocita' 1-4"}, **KEY),
               control=True)
def tool_set_print_speed(app, args):
    level = args.get("level")
    if type(level) is not int or level not in SPEED_LEVELS:
        raise ToolError("level deve essere un intero tra 1 e 4")
    params = {"level": level}
    def send(_):
        link = link_of(app.links, args["printer"])
        if isinstance(link, MoonrakerLink):
            return link.command("speed", level=level), f"M220 S{SPEED_PERCENT[level]}"
        payload = {"print": {"command": "print_speed", "param": str(level)}}
        return link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "set_print_speed", args, "print_speed", params, ("RUNNING", "PAUSE"), send)


@registry.tool("set_fan",
               "Imposta la velocita' di una ventola da 0 a 100%.",
               schema(fan={"type": "string", "enum": ["part", "aux", "chamber"]}, percent={"type": "integer", "description": "0-100"}, **KEY),
               control=True)
def tool_set_fan(app, args):
    fan, percent = args.get("fan"), args.get("percent")
    if fan not in FAN_INDEX:
        raise ToolError("fan deve essere part, aux o chamber")
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ToolError("percent deve essere un intero tra 0 e 100")
    params = {"fan": fan, "percent": percent}
    gcode = f"M106 P{FAN_INDEX[fan]} S{round(percent * 255 / 100)}"
    def send(_):
        link = link_of(app.links, args["printer"])
        if isinstance(link, MoonrakerLink):
            return link.command("fan", fan=fan, percent=percent), f"{fan} {percent}%"
        return link.gcode(gcode), gcode
    return commands.run_direct(app, "set_fan", args, "set_fan", params, None, send)


@registry.tool("set_detector",
               "Attiva o disattiva un sensore xcam. Sensibilita' opzionale per l'arresto.",
               schema(module={"type": "string", "enum": list(DETECTOR_MODULES)}, enabled={"type": "boolean"}, sensitivity={"type": "string", "enum": list(SENSITIVITIES)}, **KEY),
               control=True)
def tool_set_detector(app, args):
    module, enabled = args.get("module"), args.get("enabled")
    if module not in DETECTOR_MODULES:
        raise ToolError("module deve essere un modulo xcam valido")
    if type(enabled) is not bool:
        raise ToolError("enabled deve essere true o false")
    sensitivity = args.get("sensitivity")
    if sensitivity is not None and sensitivity not in SENSITIVITIES:
        raise ToolError("sensitivity deve essere low, medium o high")
    payload = {"xcam": {"command": "xcam_control_set", "module_name": module,
                        "control": enabled, "enable": enabled, "print_halt": True}}
    params = {"module": module, "enabled": enabled}
    if sensitivity is not None:
        payload["xcam"]["halt_print_sensitivity"] = sensitivity
        params["sensitivity"] = sensitivity
    def send(_):
        return link_of(app.links, args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "set_detector", args, "set_detector", params, None, send)


@registry.tool("set_print_option",
               "Attiva o disattiva un'opzione di stampa. Per pygmy_flow_cali indica mode: auto, on o off (calibrazione del flusso all'avvio).",
               optional_props(("option", "idempotency_key"), option={"type": "string", "description": f"{', '.join([*PRINT_OPTIONS, 'pygmy_spaghetti', 'pygmy_spaghetti_pause', 'pygmy_start_photo', 'pygmy_flow_cali', 'pygmy_default_process'])}, or filament_sensor:<name> on Klipper"}, enabled={"type": "boolean"}, process={"type": "string", "description": "Solo per pygmy_default_process: il profilo di stampa predefinito della stampante, vuoto = quello integrato"}, mode={"type": "string", "enum": list(FLOW_CALI_MODES), "description": "Solo per pygmy_flow_cali"}, **KEY),
               control=True)
def tool_set_print_option(app, args):
    option, enabled = args.get("option"), args.get("enabled")
    if str(option).startswith("filament_sensor:") and type(enabled) is bool:  # Klipper: SET_FILAMENT_SENSOR
        printer_id(app.cfg["printers"], args)
        link, name = link_of(app.links, args["printer"]), option.split(":", 1)[1]
        raw = getattr(link, "raw", {}) or {}
        if not isinstance(link, MoonrakerLink) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not any(
                f"{kind} {name}" in raw for kind in ("filament_switch_sensor", "filament_motion_sensor")):
            raise ToolError("Unknown filament sensor")
        if not link.gcode(f"SET_FILAMENT_SENSOR SENSOR={name} ENABLE={1 if enabled else 0}"):
            raise ToolError("The printer did not take the command")
        return as_text({"printer": args["printer"], "option": option, "enabled": enabled, "outcome": "sent"})
    if option == "pygmy_flow_cali":  # Pygmy's own print-start setting
        printer_id(app.cfg["printers"], args)
        mode = args.get("mode")
        if mode not in FLOW_CALI_MODES:
            raise ToolError("mode deve essere auto, on o off")
        with app.db:
            app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (args["printer"], option, mode))
        return as_text({"printer": args["printer"], "option": option, "mode": mode, "outcome": "saved"})
    if option == "pygmy_default_process":  # the print profile "Standard" uses on this printer; "" = the built-in one
        printer_id(app.cfg["printers"], args)
        process = args.get("process") or ""
        if not isinstance(process, str) or len(process) > 200:
            raise ToolError("process deve essere il nome di un profilo di stampa")
        with app.db:
            if process:
                app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (args["printer"], option, process))
            else:
                app.db.execute("DELETE FROM settings WHERE printer=? AND key=?", (args["printer"], option))
        return as_text({"printer": args["printer"], "option": option, "process": process, "outcome": "saved"})
    if option in ("pygmy_spaghetti", "pygmy_spaghetti_pause", "pygmy_start_photo") and type(enabled) is bool:  # Pygmy's own switches
        printer_id(app.cfg["printers"], args)
        with app.db:
            app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)",
                           (args["printer"], option, "on" if enabled else "off"))
        return as_text({"printer": args["printer"], "option": option, "enabled": enabled, "outcome": "saved"})
    if option not in PRINT_OPTIONS:
        raise ToolError("option deve essere un'opzione di stampa valida")
    if type(enabled) is not bool:
        raise ToolError("enabled deve essere true o false")
    payload = {"print": {"command": "print_option", option: enabled}}
    params = {"option": option, "enabled": enabled}
    def send(_):
        return link_of(app.links, args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "set_print_option", args, "set_print_option", params, None, send)


@registry.tool("clear_errors", "Pulisce gli errori mostrati dalla stampante.", schema(**KEY), control=True)
def tool_clear_errors(app, args):
    def send(_):
        link = link_of(app.links, args["printer"])
        if isinstance(link, MoonrakerLink):  # Klipper has no printer-side list to clean: forget the stored reason
            link.clear_error()
            return True, "clear_errors"
        sent = link.publish(with_sequence({"print": {"command": "clean_print_error"}}))
        if sent:
            link.publish(PUSHALL)
        return sent, "clean_print_error + pushall"
    return commands.run_direct(app, "clear_errors", args, "clear_errors", {}, None, send)


# --- Skip objects ---

KLIPPER_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,128}")  # what slicers write; no space, newline or ; can reach a gcode line


def skip_check(app, alias, ids, read=None):
    """(ids, labels, total) to skip after every check, or ToolError. labels is None when the printer's list is unknown (Bambu only)."""
    link = link_of(app.links, alias)
    pretty = app_names_models(app)[0].get(alias, alias)
    klipper = isinstance(link, MoonrakerLink)
    snapshot = link.snapshot()
    ids = list(dict.fromkeys(ids))
    objects, _png, note = read or read_objects(app, alias, link, snapshot, pretty, with_image=False)
    if not objects:
        if klipper or snapshot.get("state") not in ("RUNNING", "PAUSE") or note == OBJECTS_MISMATCH:
            raise ToolError(note or f"Nothing is printing on {pretty}")
        for i in ids:
            if not re.fullmatch(r"[0-9]{1,9}", i):
                raise ToolError(f"{pretty} has no object {i} in this print")
        return ids, None, 0
    by_id = {o["id"]: o for o in objects}
    for i in ids:
        if i not in by_id:
            raise ToolError(f"{pretty} has no object {i} in this print")
        if by_id[i]["skipped"]:
            raise ToolError(f"{by_id[i]['label']} is already skipped")
    if set(ids) >= {o["id"] for o in objects if not o["skipped"]}:
        raise ToolError("It would stop the whole print: use Stop instead")
    if klipper:
        for i in ids:
            if not KLIPPER_NAME.fullmatch(i):
                raise ToolError(f"Can't send the name of {by_id[i]['label']} safely")
    return ids, [by_id[i]["label"] for i in ids], len(objects)


@registry.tool("prepare_skip_objects",
               "Prepara il salto di oggetti in stampa, irreversibile. Solo durante stampa o pausa." + CONFIRM_RULE,
               SKIP_SCHEMA,
               control=True)
def tool_prepare_skip_objects(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    names, legacy = args.get("objects"), args.get("obj_ids")
    if names is not None and legacy is not None:
        raise ToolError("Give objects or obj_ids, not both")
    if legacy is not None:
        if isinstance(link_of(app.links, alias), MoonrakerLink):
            raise ToolError("This printer skips objects by name: use objects")
        if not isinstance(legacy, list) or not all(type(i) is int and i >= 0 for i in legacy):
            raise ToolError("Say which objects to skip")
        names = [str(i) for i in legacy]
    if not isinstance(names, list) or not names or not all(isinstance(i, str) and i for i in names):
        raise ToolError("Say which objects to skip")
    # read outside the global lock (an FTPS read must not hold it); a good list is cached, a failed read is reused below
    pretty = app_names_models(app)[0].get(alias, alias)
    warm = read_objects(app, alias, link_of(app.links, alias), link_of(app.links, alias).snapshot(), pretty, with_image=False)
    warm = None if warm[0] else warm
    with app.command_lock:
        commands.direct_ready(app, "prepare_skip_objects", alias, ("RUNNING", "PAUSE"))
        ids, labels, total = skip_check(app, alias, names, warm)
        if labels is None:
            summary = f"Salta gli oggetti {', '.join(ids)} su {alias}. Irreversibile. Pygmy could not check these ids."
        else:
            summary = f"Salta {len(ids)} di {total} oggetti su {alias} ({', '.join(labels)}). Irreversibile."
        brand = "klipper" if isinstance(link_of(app.links, alias), MoonrakerLink) else "bambu"
        return commands.issue_token(app, alias, "skip_objects", {"objects": ids, "brand": brand, "checked": labels is not None,
                                                           "job": link_of(app.links, alias).snapshot().get("subtask_name")}, summary)


@registry.tool("confirm_skip_objects",
               "Esegue il salto di oggetti preparato, dopo il si' dell'utente." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_skip_objects(app, args):
    def send(params):
        alias = args["printer"]
        link = link_of(app.links, alias)
        job = link.snapshot().get("subtask_name")
        pretty = app_names_models(app)[0].get(alias, alias)
        if params.get("job") != job:
            raise ToolError(f"The print on {pretty} changed: open Skip objects again")
        ids, labels, _total = skip_check(app, alias, params["objects"])  # the list may have changed since prepare
        if params.get("checked") and labels is None:
            raise ToolError(f"Could not re-check the objects on {pretty}, try again")
        if isinstance(link, MoonrakerLink):
            script = "\n".join(f"EXCLUDE_OBJECT NAME={n}" for n in ids)
            sent, detail = link.gcode(script), script
        else:
            payload = {"print": {"command": "skip_objects", "obj_list": [int(i) for i in ids]}}
            sent, detail = link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
        if sent:
            app.skipped.setdefault((alias, job), set()).update(ids)
            app.objects_cache.pop((alias, job), None)
        return sent, detail
    return commands.run_direct(app, "confirm_skip_objects", args, "skip_objects", None, ("RUNNING", "PAUSE"), send)


# --- Calibration ---

CALIBRATION_BITS = {"bed_leveling": 2, "vibration": 4, "motor_noise": 8}


@registry.tool("prepare_calibration",
               "Prepara una calibrazione (livellamento, vibrazioni, rumore motori): gli assi si muovono e il piatto viene sondato." + CONFIRM_RULE,
               schema(items={"type": "array", "items": {"type": "string", "enum": list(CALIBRATION_BITS)}}),
               control=True)
def tool_prepare_calibration(app, args):
    pid = printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    items = args.get("items")
    if not isinstance(items, list) or not items or not all(i in CALIBRATION_BITS for i in items):
        raise ToolError("items deve essere un sottoinsieme non vuoto di bed_leveling, vibration, motor_noise")
    items = sorted(dict.fromkeys(items))
    option = sum(CALIBRATION_BITS[i] for i in items)
    with app.command_lock:
        commands.direct_ready(app, "prepare_calibration", alias, parked)
        summary = f"Calibrazione {', '.join(items)} su {alias}: gli assi si muovono e il piatto viene sondato."
        jpeg, photo = plate_shot(app, pid)
        return [image_content(jpeg)] + commands.issue_token(app, alias, "calibration", {"items": items, "option": option}, summary, **photo)


@registry.tool("confirm_calibration",
               "Esegue la calibrazione preparata, dopo il si' dell'utente." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_calibration(app, args):
    def send(params):
        payload = {"print": {"command": "calibration", "option": params["option"]}}
        return link_of(app.links, args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "confirm_calibration", args, "calibration", None, parked, send,
                                 after_sent=lambda alias: app.axes.pop(alias, None))


# --- Answers to a printer prompt ---

def _with_err(command):
    """Payload that names the error it answers (8-hex, as the A1 accepted for resume/ignore) and the job."""
    def build(fault, raw):
        code = int(fault["full_code"], 16)
        if command in ("resume", "ignore"):
            payload = build_command(command, print_error=code, job_id=raw.get("job_id"))
            payload["print"].pop("sequence_id", None)
            return payload
        if command == "idle_ignore":
            return {"print": {"command": command, "err": f"{code:08X}", "type": 0}}
        return {"print": {"command": command, "err": f"{code:08X}", "param": "reserve",
                          "job_id": str(raw.get("job_id") or "")}}
    return build


def _plain(**body):
    return lambda fault, raw: {"print": dict(body)}


def _clean_print_error(fault, raw):
    body = {"command": "clean_print_error", "print_error": int(fault["full_code"], 16)}
    if raw.get("subtask_id"):
        body["subtask_id"] = str(raw["subtask_id"])
    return {"print": body}


# Bambu's public per-code button ids -> MQTT payload (docs/bambu-interactions.md section 2). Ids missing here
# (6, 13, 37, 39, 41, 49, 57) are app navigation or need data we do not have: never offered.
ANSWER_PAYLOADS = {
    **{i: _with_err("resume") for i in (2, 3, 4, 12, 28)},
    5: _with_err("stop"),
    7: _plain(command="ams_control", param="done"),
    8: _plain(command="ams_control", param="resume"),
    9: _plain(command="ams_control", param="resume"),
    11: _clean_print_error,
    23: _with_err("idle_ignore"),
    24: _plain(command="refresh_nozzle"),
    25: _with_err("ignore"), 27: _with_err("ignore"),
    29: _plain(command="buzzer_ctrl", mode=0),
    34: _plain(command="ams_control", param="resume"),
    35: _plain(command="auto_stop_ams_dry"),
    51: _plain(command="ams_control", param="abort"),
    54: _plain(command="close_air_filt"),
    75: _plain(command="ams_control", param="resume", mc_remind_disable=True),
}
ANSWER_LABELS = {
    2: "Resume printing", 3: "Resume (defects acceptable)", 4: "Resume (problem solved)",
    12: "Filament loaded, resume", 28: "Problem solved, resume", 5: "Stop printing",
    7: "Filament extruded, continue", 8: "Not extruded yet, retry", 9: "Finished, continue",
    11: "OK", 23: "No reminder next time", 24: "Recheck nozzle", 25: "Ignore, don't remind",
    27: "Ignore and resume", 29: "Turn off the fire alarm", 34: "Retry (problem solved)",
    35: "Stop drying", 51: "Abort", 54: "Disable purification for this print",
    75: "Ignore, don't remind (AMS)",
}
# These name the error code, which we only know for an 8-hex print_error (an HMS full code is 16 hex).
ANSWER_NEEDS_ERR = {2, 3, 4, 12, 28, 5, 11, 23, 25, 27}


def answers_for(fault):
    """The fault's catalogue buttons we can send, as {id, label}, in catalogue order."""
    plain_error = len(fault.get("full_code") or "") == 8
    return [{"id": i, "label": ANSWER_LABELS[i]} for i in fault.get("actions") or []
            if i in ANSWER_PAYLOADS and (plain_error or i not in ANSWER_NEEDS_ERR)]


def _active_fault(app, alias, code):
    fault = next((f for f in read_status(app.links, alias).get("hms_errors") or [] if f.get("full_code") == code), None)
    if fault is None:
        raise ToolError("La stampante non lo chiede più")
    return fault


@registry.tool("prepare_answer",
               "Prepara la risposta a un messaggio della stampante Bambu (un pulsante di attention[].answers: id e code). I messaggi di sicurezza richiedono il si' dell'utente." + CONFIRM_RULE,
               schema(code={"type": "string", "description": "attention[].code del messaggio"}, action={"type": "integer", "description": "id del pulsante da attention[].answers"}),
               control=True)
def tool_prepare_answer(app, args):
    printer_id(app.cfg["printers"], args)
    alias, code, action = args["printer"], args.get("code"), args.get("action")
    if not is_bambu(app.links, alias):
        raise ToolError(f"{alias} è una stampante Klipper: nessun prompt Bambu a cui rispondere")
    with app.command_lock:
        commands.direct_ready(app, "prepare_answer", alias, None)
        fault = _active_fault(app, alias, code)
        offered = {a["id"]: a["label"] for a in answers_for(fault)}
        if type(action) is not int or action not in offered:
            raise ToolError(f"Risposta {action} non disponibile per {code}: usa uno degli id in attention[].answers")
        summary = f"Rispondere '{offered[action]}' al messaggio {code} su {alias}: {fault.get('description')}"
        return commands.issue_token(app, alias, "answer", {"code": code, "action": action}, summary)


@registry.tool("confirm_answer",
               "Invia la risposta preparata al messaggio della stampante, dopo il si' dell'utente. Rifiuta se la stampante non lo chiede più." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_answer(app, args):
    def send(params):
        alias = args["printer"]
        fault = _active_fault(app, alias, params["code"])  # re-read: the prompt may have gone while the user thought
        if params["action"] not in {a["id"] for a in answers_for(fault)}:
            raise ToolError("La stampante non lo chiede più")
        link = link_of(app.links, alias)
        with link.lock:
            raw = dict(link.raw)
        payload = ANSWER_PAYLOADS[params["action"]](fault, raw)
        return link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "confirm_answer", args, "answer", None, None, send,
                                 after_sent=lambda alias: app.axes.pop(alias, None))


# --- Load and unload the external spool ---

def _has_ams(raw):
    return any(isinstance(u, dict) for u in raw.get("ams") or [])


def external_loaded(raw):
    """True/False for the external spool, None when unknown (also Klipper, or an AMS slot is the active one)."""
    tray = raw.get("tray_now")
    if not isinstance(tray, int) or isinstance(tray, bool):
        return None
    if _has_ams(raw):  # the sensor and the slot number say nothing about the external spool once an AMS is feeding
        return True if tray == 254 else False if tray == NO_FILAMENT_TRAY else None
    sensor = raw.get("filament_sensor") is True
    if tray == 254 or (sensor and tray != NO_FILAMENT_TRAY):
        return True
    return False if tray == NO_FILAMENT_TRAY and not sensor else None


# Step labels by ams_status low byte (docs/bambu-interactions.md section 3).
EXTERNAL_STEPS = {2: "Heat the nozzle", 5: "Push new filament into extruder", 6: "Confirm extruded", 7: "Purge old filament"}
AMS_STEPS = {2: "Heat the nozzle", 3: "Cut filament", 4: "Pull back current filament", 6: "Push new filament into extruder",
             8: "Confirm extruded", 0x0B: "Confirm extruded"}


def filament_change(raw):
    """What the printer is doing while it loads or unloads, or None."""
    status = raw.get("ams_status")
    if not isinstance(status, int) or status >> 8 != 1:
        return None
    sub = status & 0xFF
    kind = "unload" if raw.get("stage") == 22 else "load"
    if raw.get("tray_now") == 254 or not _has_ams(raw):
        step = EXTERNAL_STEPS.get(sub) or AMS_STEPS.get(sub)
    elif sub == 5:
        step = "Push new filament" if kind == "unload" else "Cut or push filament"
    elif sub == 7:
        step = "Pull back filament" if kind == "unload" else "Purge old filament"
    else:
        step = AMS_STEPS.get(sub)
    temps = raw.get("temperatures") or {}
    return {"kind": kind, "step": step or "Working", "nozzle": temps.get("nozzle"), "target": temps.get("nozzle_target")}


AT_PRINTER = "Da fare davanti alla stampante: "
LOAD_FILAMENT = {"print": {"command": "ams_change_filament", "ams_id": 255, "slot_id": 254,
                           "target": 254, "curr_temp": -1, "tar_temp": -1}}


def _unload_temp(raw):
    temp = (raw.get("temperatures") or {}).get("nozzle")
    return temp if isinstance(temp, (int, float)) and temp >= 180 else 210


@registry.tool("prepare_load_filament",
               "Prepara il carico della bobina esterna: l'ugello si scalda." + CONFIRM_RULE,
               schema(),
               control=True)
def tool_prepare_load_filament(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    with app.command_lock:
        raw = commands.direct_ready(app, "prepare_load_filament", alias, parked)
        if external_loaded(raw) is True:
            raise ToolError("filamento già caricato: prima scaricalo")
        summary = f"{AT_PRINTER}carico della bobina esterna su {alias}: l'ugello si scalda."
        return commands.issue_token(app, alias, "load_filament", {}, summary)


@registry.tool("confirm_load_filament",
               "Esegue il carico della bobina esterna preparato, dopo il si' dell'utente." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_load_filament(app, args):
    def send(_):
        return link_of(app.links, args["printer"]).publish(with_sequence(json.loads(json.dumps(LOAD_FILAMENT)))), json.dumps(LOAD_FILAMENT, ensure_ascii=False)
    return commands.run_direct(app, "confirm_load_filament", args, "load_filament", None, parked, send,
                                 after_sent=lambda alias: app.axes.pop(alias, None))


@registry.tool("prepare_unload_filament",
               "Prepara lo scarico della bobina esterna: l'ugello si scalda." + CONFIRM_RULE,
               schema(),
               control=True)
def tool_prepare_unload_filament(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    with app.command_lock:
        raw = commands.direct_ready(app, "prepare_unload_filament", alias, parked)
        if external_loaded(raw) is False:
            raise ToolError("nessun filamento caricato")
        temp = _unload_temp(raw)
        summary = f"{AT_PRINTER}scarico della bobina esterna su {alias}: l'ugello si scalda (temperatura decisa dalla stampante)."
        return commands.issue_token(app, alias, "unload_filament", {"temp": temp}, summary)


@registry.tool("confirm_unload_filament",
               "Esegue lo scarico della bobina esterna preparato, dopo il si' dell'utente." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_unload_filament(app, args):
    def send(params):
        t = params["temp"]
        payload = {"print": {"command": "ams_change_filament", "ams_id": 255, "slot_id": 255,
                             "target": 255, "curr_temp": t, "tar_temp": t}}
        return link_of(app.links, args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return commands.run_direct(app, "confirm_unload_filament", args, "unload_filament", None, parked, send,
                                 after_sent=lambda alias: app.axes.pop(alias, None))
