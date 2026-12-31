"""What a printer says: status, faults and their history, the data a slicer needs.

Results are built from allowlisted fields (`STATUS_FIELDS`), so serial, IP and tokens cannot leak.
"""
import time

import library
import onboard
import slicer
from accessory_views import DRY_PROFILES, dryer_suggest
from core import commands, settings
from core.lookup import is_bambu, printer_id, read_status
from core.registry import Registry
from core.schema import FILE_ID, as_text, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from printer_link import as_int
from tools.accessories import accessories_status
from tools.filament import (
    DRY_MODELS, NOZZLE_DIAMETERS, NOZZLE_TYPES, PLATE_TYPES, file_fits, load_upload, name_slots, plate_type, printer_filaments, spool_profiles,
)
from tools.motion import axes_of
from tools.options import answers_for, filament_change, flow_cali, flow_cali_shown, start_photo_on
from tools.orca import cfg_nozzle, default_process_of, user_preset_pools
from tools.power import auto_off_get, power_state
from tools.print_start import plate_clear_pending, plate_state
from tools.printers import app_names_models, envelope_name_of, envelope_of, model_code, profile_of, tested_model
from tools.spaghetti import spaghetti_pause_on, spaghetti_watch_on

registry = Registry()


# --- Faults ---

SEVERITY = {0: "non valido", 1: "errore (stampa ferma)", 2: "avviso (stampa in pausa)", 3: "notifica"}
# Filament-path prompts seen on the real A1: a person has to look or act. Anything else counts as safety.
# ponytail: exact codes only, add new ones as they are seen; a code answerable by the agent needs an answer tool first.
HANDS_ON_HMS = {(7, "0x20002"), (7, "0x8006"), (7, "0x8007")}


def hms_handling(item):
    if (item.get("module"), item.get("code")) in HANDS_ON_HMS:
        return "persona"
    return "notifica" if item.get("severity") in commands.NOTICE_SEVERITIES else "sicurezza"


def record_error_codes(app, raw, printer):
    """Keep every fault code seen, so one that has no text yet can be described later."""
    # ponytail: in-memory throttle, a restart may rewrite each code once more.
    try:
        if app.db is None:
            return
        now = time.time()
        with app.db:
            for item in raw.get("hms_errors") or []:
                code = item.get("full_code")
                key = (printer, code)
                if not code or now - app.error_code_writes.get(key, 0) < 60:
                    continue
                app.error_code_writes[key] = now
                app.db.execute(
                    "INSERT INTO error_codes (printer, code, description, first_seen, last_seen, count) "
                    "VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(printer, code) DO UPDATE SET "
                    "last_seen=excluded.last_seen, count=count+1, description=excluded.description",
                    (printer, code, item.get("description"), now, now))
    except Exception:  # Bookkeeping must never break a status read.
        pass


def fault_actions(app, raw, printer=None):
    """Tools that can answer a paused fault remotely: resume/stop, plus ignore for a Bambu popup."""
    if raw.get("state") != "PAUSE":
        return []
    return ["resume", "stop"] + (["ignore"] if as_int(raw.get("print_error")) and is_bambu(app.links, printer) else [])


def attention(app, raw, printer=None):
    actions = fault_actions(app, raw, printer)
    found = [{"handling": hms_handling(e), "description": e.get("description"), "actions": actions,
              "code": e.get("full_code"), "answers": answers_for(e)}
             for e in raw.get("hms_errors") or []]
    record_error_codes(app, raw, printer or "")
    # A Klipper error seen while idle (e.g. a probe miss during homing): shown and notified, not an active HMS fault.
    return found + ([{"handling": "sicurezza", "description": raw["idle_error"]}] if raw.get("idle_error") else [])


@registry.tool("hms_diagnose",
               "Errori HMS attivi con codice, modulo, gravita', descrizione, azioni possibili e handling (persona o sicurezza). Each error lists the tools that can answer it (resume, ignore, stop): use them only with the user's yes; ignore skips a warning the printer asks about.",
               schema())
def tool_hms_diagnose(app, args):
    raw = status_of(app, args)
    errors = [
        {
            "code": item.get("code"),
            "module": item.get("module"),
            "severity": SEVERITY.get(item.get("severity"), "sconosciuta"),
            "actions": item.get("actions") or fault_actions(app, raw, args["printer"]),
            "description": item.get("description"),
            "handling": hms_handling(item),
            "needs_person": hms_handling(item) == "persona",
        }
        for item in raw.get("hms_errors") or []
    ]
    return as_text({"printer": args["printer"], "connected": raw.get("connected"), "errors": errors})


@registry.tool("error_log",
               "Every printer error code Pygmy has seen, newest first (max 50): printer, code, description, first_seen, last_seen, count.",
               {"type": "object", "properties": {}, "required": []})
def tool_error_log(app, _args):
    if app.db is None:
        return as_text([])
    keys = ("printer", "code", "description", "first_seen", "last_seen", "count")
    rows = app.db.execute(f"SELECT {', '.join(keys)} FROM error_codes "
                          "ORDER BY last_seen DESC LIMIT 50").fetchall()
    return as_text([dict(zip(keys, row)) for row in rows])


# --- Status ---

STATUS_FIELDS = (
    "connected", "state", "subtask_name", "progress", "remaining_time", "layer_num",
    "total_layers", "temperatures", "door_open", "speed_level", "chamber_light", "lights", "print_error",
    "stage", "prepare_percent", "fans", "xcam", "options",
    "speed_percent", "heatbreak_fan", "print_source", "pressure_advance", "nozzle_diameter",
    "nozzle_type", "wifi_signal", "sd_card", "filament_sensor", "tray_now", "ams_status",
    "firmware_update", "timelapse", "camera_recording", "plate_detection", "diagnostics",
    "firmware_version", "nozzles",
)
CHAMBER_PLACEHOLDERS = (0, 5)  # what sensorless Bambu printers put in chamber_temper (A1/P1: a constant 5)


def status_of(app, args):
    printer_id(app.cfg["printers"], args)  # Rejects unknown aliases.
    return read_status(app.links, args["printer"])


def pygmy_lists(app, alias):
    """Queue, Ready to print and waiting requests for the status, from the local DB only (no printer round-trip, no pruning)."""
    queue = [n for fid, n in app.db.execute("SELECT q.file_id, u.name FROM queue q JOIN uploads u ON u.file_id=q.file_id "
                                            "WHERE q.printer=? ORDER BY q.id", (alias,)) if library.exists(fid)]
    ready = [n for fid, n in app.db.execute("SELECT file_id, name FROM uploads ORDER BY file_id DESC") if library.exists(fid)]
    pending = app.db.execute("SELECT COUNT(*) FROM print_requests WHERE printer=? AND status='pending'", (alias,)).fetchone()[0]
    return {"queue_files": queue, "ready_files": ready, "requests_pending": pending}


def ams_suggestions(units, accessories):
    """Each AMS unit's own drying `suggest`, and the dryer/bay overlays of the filament dryers that feed it."""
    for unit in units:
        mats = [s["material"] for s in unit["slots"] if not s["empty"]]
        top = DRY_MODELS.get(unit.get("model"))
        unit["suggest"] = dryer_suggest(mats, 45 if top else None, top, f"AMS {unit['unit']}")
        for acc in accessories:
            if acc.get("kind") != "dryer" or acc.get("ams") != unit["unit"]:
                continue
            bays = acc["bays"]
            lows, highs = [b["min"] for b in bays if b["min"] is not None], [b["max"] for b in bays if b["max"] is not None]
            suggest = None if not bays else bays[0]["suggest"] if len(bays) == 1 else dryer_suggest(
                mats, max(lows, default=None), min(highs, default=None), f"AMS {unit['unit']}")
            unit["dryer"] = {"id": acc["id"], "name": acc["name"], "per_bay": acc["per_bay"], "text": acc["text"],
                             "drying": any(b["drying"] for b in bays), "suggest": suggest}
            for j, slot in enumerate(unit["slots"]):
                bay = next((b for b in bays if b["bay"] == j + 1), None) if acc["per_bay"] else bays[0] if bays else None
                if bay:
                    slot["bay"] = {"n": bay["bay"], "text": bay["text"], "current": bay["current"], "humidity": bay["humidity"],
                                   "left_s": bay["left_s"], "drying": bay["drying"], "suggest": bay["suggest"]}


def chamber_reading(app, alias, raw, code, klipper):
    """The chamber temperature to show, None when the printer has no chamber sensor.

    Klipper: chamber_temp is set only from a chamber object in objects/list, so it is real.
    Bambu: models known to have no sensor never show it; listed sensor models always do; any other
    model (H2S, a new one) shows it once a value other than the 0/5 placeholder has been seen.
    """
    value = raw.get("chamber_temp")
    if type(value) not in (int, float):
        return None
    if klipper:
        return value
    known = onboard.chamber_sensor(code)
    if known is False:
        return None
    if known is None and alias not in app.chamber_seen:
        if value in CHAMBER_PLACEHOLDERS:
            return None
        app.chamber_seen.add(alias)
    return value


def status_dict(app, args):
    raw = status_of(app, args)
    result = {key: raw.get(key) for key in STATUS_FIELDS}
    result["printer"] = args["printer"]
    result["filament_change"] = filament_change(raw)
    result["hms_count"] = len(raw.get("hms_errors") or [])
    result["attention"] = attention(app, raw, args["printer"])
    if app.db is not None:
        result["awaiting_plate_clear"] = plate_clear_pending(app, args["printer"])
    # Material and colour only: the raw tray also carries the spool's RFID uid.
    tray = (raw.get("vt_tray") or [{}])[0] or {}
    result["spool"] = {"material": tray.get("tray_type") or None, "color": tray.get("tray_color") or None}
    spool = {"state": tray.get("tray_type") or "empty"}
    color = str(tray.get("tray_color") or "")[:6]
    if color:
        spool["color"] = f"#{color}"
    if tray.get("tray_sub_brands"):
        spool["name"] = tray["tray_sub_brands"]
    spool["nozzle_temp_min"] = tray.get("nozzle_temp_min")
    spool["nozzle_temp_max"] = tray.get("nozzle_temp_max")
    result["external_spool"] = spool
    trays = onboard.ams_trays(raw.get("ams"))
    if trays:
        result["ams"] = trays
    # Read live on every call (an AMS moves between printers); a unit with every slot empty is still there.
    units = onboard.ams_units(raw.get("ams"), raw.get("tray_now"), raw.get("ams_exist_bits"))
    if units:
        result["ams_units"] = units
    name_slots(app, args["printer"], (result.get("ams") or []) + [sl for u in units or [] for sl in u.get("slots") or []])
    result["spaghetti_engine"] = app.spaghetti_running
    result["options"] = {**(result.get("options") or {}), "pygmy_spaghetti": spaghetti_watch_on(app, args["printer"]),
                         "pygmy_spaghetti_pause": spaghetti_pause_on(app, args["printer"]),
                         "pygmy_start_photo": start_photo_on(app, args["printer"])}
    if flow_cali_shown(app, args["printer"], raw):
        result["options"]["pygmy_flow_cali"] = flow_cali(app, args["printer"])
    for key, val in raw.items():  # Klipper runout sensors: a switch in Options, filament in or out beside it
        kind, _, name = key.partition(" ")
        if kind in ("filament_switch_sensor", "filament_motion_sensor") and isinstance(val, dict) and "enabled" in val:
            result["options"][f"filament_sensor:{name}"] = bool(val["enabled"])
            result.setdefault("filament_sensors", {})[name] = bool(val.get("filament_detected"))
    code = model_code(args["printer"])
    chamber = chamber_reading(app, args["printer"], raw, code, isinstance(app.links.get(args["printer"]), MoonrakerLink))
    if chamber is not None:
        result["chamber_temp"] = chamber
    if isinstance(raw.get("chamber_heater"), dict):  # Klipper heater_generic found by name: target, power, range
        result["chamber_heater"] = raw["chamber_heater"]
    if onboard.chamber_sensor(code):  # the door bit is read only on the models it was checked on
        result["door"] = "ON" if raw.get("door_open") else "OFF"
    if app.db is not None:
        result["accessories"], result["room"] = accessories_status(app, args["printer"], raw)
    result["dry_presets"] = [{"label": n, "temp": t, "hours": h, "rh": rh} for n, t, h, rh in DRY_PROFILES]
    if units:
        ams_suggestions(units, result.get("accessories") or [])
    result["motion_style"] = "jog" if envelope_name_of(app, args["printer"]) == "KLIPPER" else "absolute"
    try:  # a Klipper printer that has not answered toolhead yet has no limits: greys Motion, no error
        result["motion"] = envelope_of(app, args["printer"]) or False  # the app's limits; False greys Motion
    except ToolError:
        result["motion"] = False
    watch = app.watches.get(args["printer"])
    if watch:
        result["spaghetti"] = {"verdict": watch.verdict, "score": watch.score, "error": watch.error,
                               "paused": getattr(watch, "paused", None) is True}
    # ponytail: no link (tests, printer not configured) shows "not homed"
    try:
        axes = axes_of(app, args["printer"], raw)
        result["axes"] = {"homed": axes["homed"], "pos": axes["pos"]}
        live = raw.get("axes") or {}  # Klipper: per-axis homing and a real position, even when only one axis is homed
        if live:
            result["axes"]["homed_axes"] = live.get("homed") or ""
            if len(live.get("pos") or []) >= 3:
                result["axes"]["pos"] = {axis: round(live["pos"][i], 2) for i, axis in enumerate("xyz")}
    except Exception:
        result["axes"] = {"homed": False, "pos": dict.fromkeys("xyz")}
    return result


@registry.tool("status",
               "Stato attuale della stampante: progresso, temperature, errori HMS. attention elenca i messaggi attivi: handling persona = serve un intervento manuale da chiedere all'utente; sicurezza = non rispondere mai da solo; notifica = solo informazione (es. scheda SD piena), non blocca la stampante.",
               schema())
def tool_status(app, args):
    return as_text(status_dict(app, args))


# --- Printer info ---

@registry.tool("printer_info",
               "Dati per lo slicing: modello, ugello, filamento caricato con grammi rimasti, stampanti disponibili, se e' libera. plate = piatto visto ora dalla camera: clear, occupied o unknown con il motivo. null = dato non noto, non indovinarlo. Con file_id la risposta ha anche fits: null = questa stampante e' adatta al file affettato (modello e ugello), altrimenti il motivo.",
               optional_props((), **FILE_ID))
def tool_printer_info(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    file_id = args.get("file_id")
    if file_id is not None and (type(file_id) is not int or app.db is None or app.db.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None):
        raise ToolError("File not found")
    raw = read_status(app.links, alias)
    try:
        model = commands.load_profile(app, alias).get("model")
    except ToolError:
        model = None
    try:
        slicer_model = commands.load_profile(app, alias).get("slicer_model")
    except ToolError:
        slicer_model = None
    reason = commands.blocked_reason("start", raw)
    if reason is None and app.db is not None:  # same rule as the command itself: a late stop on Klipper settles here too
        try:
            commands.assert_unlocked(app, alias, "start")
        except ToolError:
            reason = "the last command's outcome is unknown: run recheck"
    nozzle = (raw.get("nozzles") or [{}])[0]
    # The printer keeps reporting the last filament after an unload, so 255 must hide it.
    # ponytail: external spool only, like check_compatible; add AMS trays once one is connected and its data can be seen.
    filaments = printer_filaments(app, alias, raw)
    names, models = app_names_models(app)
    options = {}
    if flow_cali_shown(app, alias, raw):
        options["pygmy_flow_cali"] = flow_cali(app, alias)
    return as_text({
        "printer": alias,
        "available_printers": sorted(app.cfg["printers"]),
        "ha_share": settings.ha_shared(app.db, alias),
        "names": names,
        "models": models,
        "profile": profile_of(app, alias),
        "model": model,
        "slicer_model": slicer_model,
        "tested": tested_model(app, alias),
        # Klipper reports no nozzle: the one in its machine config (what the slicer uses) is shown instead.
        "nozzle": {"diameter": nozzle.get("nozzle_diameter") or cfg_nozzle(alias), "type": nozzle.get("nozzle_type") or None},
        "ams_present": bool(raw.get("ams")),
        "filaments": filaments,
        "slicer": slicer.available(),
        "orca_cad": bool(app.cfg.get("orca_wake_url")),
        "default_slot": filaments[0]["slot"] if filaments else None,
        "connected": raw.get("connected"),
        "power": power_state(app, alias),
        "auto_off": auto_off_get(app, alias),
        "state": raw.get("state"),
        "free": reason is None,
        "not_free_reason": reason,
        "awaiting_plate_clear": app.db is not None and plate_clear_pending(app, alias),
        "attention": attention(app, raw, alias),
        "plate": plate_state(app, raw),
        "plate_type": plate_type(app, alias) if app.db is not None else None,
        "choices": {"nozzle_diameters": NOZZLE_DIAMETERS, "nozzle_types": NOZZLE_TYPES, "plate_types": PLATE_TYPES,
                    "spool_profiles": spool_profiles(app, alias),
                    "user_processes": sorted(user_preset_pools(alias)[2]),
                    "default_process": default_process_of(app, alias)},
        **({"options": options} if options else {}),
        **({"fits": file_fits(commands.load_profile(app, alias), load_upload(app, file_id), raw, alias)} if file_id is not None else {}),
    })
