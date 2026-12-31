"""Starting a print: the plate to clear, the sheet with photo and spools, a reprint, and the confirmed start.

Nothing here sends a start: that is `execute` in `core/commands.py`, once per idempotency key.
"""
import base64
import json
import re
import sys
import time

import ftps
import library
import onboard
from core import commands
from core.lookup import link_of, printer_id, read_status
from core.registry import Registry
from core.schema import FILE_ID, KEY, SLOT, SLOTS, TOKEN, as_text, image_content, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from printer_link import check_fingerprint
from threemf import filaments_of, inspect_3mf, plate_png, sliced_plate
from tools.camera import snapshot_jpeg, store_photo
from tools.filament import (
    check_compatible, feed_for, filament_note, load_upload, multi_feed_tuple, pick_slot, plate_mismatch, slots_feed, spool_sheet,
    token_filaments, upload_color,
)
from tools.files import FTPS_WAIT, _job_key, _printer_files_state, _read_klipper_files, finish_print, forget_objects, ftps_lock, print_history
from tools.options import start_photo_on
from tools.printers import app_names_models

registry = Registry()


# --- The plate to clear, and what is seen of it ---

ENDED, STARTED = ("FINISH", "FAILED"), ("PREPARE", "RUNNING")


def track_plate(app, alias, state, name=None):
    """Pygmy owns "plate to clear": on when a print ends, off when the next one starts or someone clears it.

    The printer does not report it. A restart forgets the previous state, so no plate edge is invented after one.
    `name` is the job the printer reports now; it decides which history row the end belongs to.
    """
    prev, app.last_state[alias] = app.last_state.get(alias), state
    if prev == state:
        return
    if not (prev in ("RUNNING", "PAUSE") and state in ("RUNNING", "PAUSE")):
        forget_objects(app, alias)  # a print run starts or ends: its object list and skipped ids are over
    if state in ENDED and prev in (None, "PREPARE", "RUNNING", "PAUSE"):
        finish_print(app, alias, "ok" if state == "FINISH" else "failed", name)  # Klipper states map to the same words
    if prev is None:
        return
    if prev in ("RUNNING", "PAUSE") and state in ENDED:
        set_plate_pending(app, alias, True)
    elif state in STARTED and prev not in ("RUNNING", "PAUSE", "PREPARE"):
        set_plate_pending(app, alias, False)


def set_plate_pending(app, alias, on):
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'plate_pending', ?)", (alias, "1" if on else "0"))


def plate_clear_pending(app, alias):
    row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='plate_pending'", (alias,)).fetchone()
    return bool(row and row[0] == "1")


@registry.tool("plate_cleared",
               "Segna il piatto come liberato dopo una stampa finita: solo quando the user lo dice o lo vede dalla foto.",
               schema(),
               control=True)
def tool_plate_cleared(app, args):
    printer_id(app.cfg["printers"], args)
    set_plate_pending(app, args["printer"], False)
    return as_text({"printer": args["printer"], "awaiting_plate_clear": False})


def watch_plates(app):
    """Every 5 s: the plate flag must not depend on someone polling."""
    while True:
        for alias in list(app.links):
            try:
                snap = link_of(app.links, alias).snapshot()
                track_plate(app, alias, str(snap.get("state") or "").upper() or None, snap.get("subtask_name"))
            except Exception as err:  # The next round tries again.
                print(f"piatto {alias}: {err}", file=sys.stderr, flush=True)
        time.sleep(5)


def plate_state(app, raw):
    """No plate sensor: only a running print is known. Otherwise whoever asks looks at plate_photo."""
    if raw.get("connected") is True and raw.get("state") not in commands.ACTIONS["start"]["from"]:
        return {"state": "occupied", "reason": f"stampante nello stato {raw.get('state')}"}
    return {"state": "unknown", "reason": "decidi dalla foto con plate_photo"}


# --- The confirm sheet of a new print ---

@registry.tool("prepare_print_start",
               "Controlla stampante e file e scatta la foto del piatto. Mostra foto, photo_url e riepilogo completo, avvisi sulla bobina compresi, all'utente e chiama il confirm solo dopo il suo si' esplicito.",
               {**schema(**FILE_ID, **SLOT), "required": ["printer", "file_id"]},
               control=True)
def tool_prepare_print_start(app, args):
    pid = printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    commands.require_support(app, alias, "start")
    file_id = args.get("file_id")
    upload = load_upload(app, file_id)
    try:
        data = library.read(file_id)
    except FileNotFoundError:
        data = b""
    thumb = plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", True) if data else None
    return start_sheet(app, alias, pid, upload, upload_color(app, file_id), file_id,
                       {"file_id": args["file_id"]}, args.get("slot"), filaments_of(data) if data else [], thumb)


def stored_feed(app, file_id):
    """The trays Print now (or a chosen slot) stored for this file, unchecked; None when nothing was picked."""
    row = app.db.execute("SELECT feed FROM uploads WHERE file_id=?", (file_id,)).fetchone() if app.db is not None and file_id is not None else None
    return json.loads(row[0]) if row and row[0] else None


def start_sheet(app, alias, pid, upload, color, file_id, params, slot=None, filaments=(), thumb=None):
    """The checks, the plate photo and the confirm token of a print start; `params` is what the token carries.

    The answer carries feed/trays/fixed (the spool per colour, for the app) and thumb (base64 plate PNG or None).
    """
    with app.command_lock:
        commands.assert_unlocked(app, alias)
        raw = read_status(app.links, alias)
        profile = commands.load_profile(app, alias)
        if slot:
            pick_slot(app, slot, file_id, raw)
        reason = commands.blocked_reason("start", raw) or check_compatible(app, profile, upload, raw, color, file_id, list(filaments), alias) or plate_mismatch(app, alias, upload)
        if reason:
            raise ToolError(f"Can't start on {alias}: {reason}")
        photo = start_photo_on(app, alias)
        jpeg = snapshot_jpeg(app, pid) if photo else None
        weight = f", {upload['weight_g']} g" if upload["weight_g"] is not None else ""
        feed_note = None
        if profile.get("kind") != "moonraker":  # Klipper: no AMS feed, like check_compatible
            try:
                feed_note = feed_for(upload, raw, color)[1]
            except (ValueError, ftps.UploadError):
                feed_note = None
        summary = (
            f"Avvio di '{upload['name']}' su {alias}: {upload['filament']}, ugello {upload['nozzle']}, "
            f"circa {upload['time_s'] // 60} minuti{weight}. {filament_note(alias, upload)}"
            + (" Guarda la foto: il piatto deve essere libero." if photo else "")
        )
        if slot:
            summary += f" Slot: {slot} (chosen)."
        if feed_note and not slot:  # a chosen slot wins over the nearest colour
            summary += " Colour: " + feed_note + "."
        for unit in raw.get("ams_units") or []:
            if unit.get("drying"):
                summary += (f" AMS {unit.get('unit')} is drying: some printers refuse to start a print while an AMS is drying;"
                            " stop the drying first if the start fails.")
        spools = spool_sheet(app, alias, raw, upload, color, list(filaments), stored_feed(app, file_id))
        photo_kw = {"photo_url": store_photo(app, jpeg)} if photo else {}
        text = commands.issue_token(app, alias, "start", params, summary, **photo_kw, **spools, thumb=thumb)
        return [image_content(jpeg)] + text if photo else text


# --- Print a file again ---

def _busy_reason(app, alias, raw):
    name = app_names_models(app)[0].get(alias, alias)
    state = raw.get("state")
    return f"{name} is paused" if state == "PAUSE" else f"{name} is printing" if state in ("RUNNING", "PREPARE") else None


def _reprint_download(app, alias, link, name):
    """(path, bytes) of a .3mf still on the Bambu printer, or None when it is not there. ToolError when the printer cannot be read."""
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    listing, _error, _reading = _printer_files_state(app, alias)
    if listing is not None:
        paths = [f["path"] for f in listing if f["name"] == name and f.get("path") and f.get("on_printer")]
    else:  # no listing yet: "not listed" is not "gone", so ask the printer for the file itself
        paths = [name, f"cache/{name}"]
    pretty = app_names_models(app)[0].get(alias, alias)
    lock = ftps_lock(app, alias)
    if not lock.acquire(timeout=FTPS_WAIT):
        raise ToolError(f"{pretty} is busy reading its files, try again in a moment")
    try:
        for path in paths:
            try:
                return path, ftps.download(link.host, link.access_code, path, check_cert=pin)
            except ftps.NotFoundError:
                continue  # only a missing file moves on to the next path or the library copy
            except ftps.FtpError as err:
                raise ToolError(f"Could not read {name} from the printer: {err}") from err
    finally:
        lock.release()
    return None


@registry.tool("prepare_reprint",
               "Prepares printing a file again from the printer's own storage (or Pygmy's copy if it left the printer). Use a name from printer_files. Same answer and same confirm_print_start as prepare_print_start.",
               optional_props(("name",), name={"type": "string", "description": "File name as printer_files lists it"}),
               control=True)
def tool_prepare_reprint(app, args):
    """Print a file again: from the printer's own storage, else from Pygmy's copy. Same sheet and confirm as a new print."""
    pid = printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    commands.require_support(app, alias, "start")
    name = args.get("name")
    pretty = app_names_models(app)[0].get(alias, alias)
    klipper = isinstance(link_of(app.links, alias), MoonrakerLink)  # Klipper names are checked against its own listing, so dir/x.gcode works
    if (not isinstance(name, str) or not name.strip() or any(ord(c) < 32 for c in name)
            or (not klipper and (any(c in name for c in "/\\") or name.strip() == ".."))):
        raise ToolError("Invalid file name")
    raw = read_status(app.links, alias)
    reason = _busy_reason(app, alias, raw)  # before any download
    if reason:
        raise ToolError(f"Can't reprint: {reason}")
    commands.assert_unlocked(app, alias)  # cheap refusals before any download
    reason = commands.blocked_reason("start", raw)
    if reason:
        raise ToolError(f"Can't reprint: {reason}")
    link = link_of(app.links, alias)
    if isinstance(link, MoonrakerLink):
        files, _error, _reading = _printer_files_state(app, alias)
        if files is None:
            files = _read_klipper_files(link)
        if not any(f["name"] == name and f.get("path") for f in files):
            raise ToolError(f"Can't reprint: the file is no longer on {pretty}")
        with app.command_lock:
            commands.assert_unlocked(app, alias)
            raw = read_status(app.links, alias)
            reason = commands.blocked_reason("start", raw)
            if reason:
                raise ToolError(f"Can't start on {alias}: {reason}")
            photo = start_photo_on(app, alias)
            jpeg = snapshot_jpeg(app, pid) if photo else None
            summary = f"Reprint of '{name}' on {alias}." + (" Guarda la foto: il piatto deve essere libero." if photo else "")
            path = next(f["path"] for f in files if f["name"] == name and f.get("path"))
            try:
                png = link.thumbnail(path)
            except Exception:  # noqa: BLE001 - a missing picture never blocks the start
                png = None
            spools = spool_sheet(app, alias, raw, {"filament": None}, None, [])
            photo_kw = {"photo_url": store_photo(app, jpeg)} if photo else {}
            text = commands.issue_token(app, alias, "start", {"reprint": {"name": name, "path": path}}, summary,
                                          **photo_kw, **spools,
                                          thumb=base64.b64encode(png).decode() if isinstance(png, bytes) else None)
            return [image_content(jpeg)] + text if photo else text
    def library_copy(why):  # Pygmy's own copy of the newest job with this name, if it still exists
        key = _job_key(name)
        newest = next((h for h in print_history(app, alias, 500) if _job_key(h["name"]) == key), None)  # the row printer_files shows
        file_id = newest["file_id"] if newest and newest["file_id"] and library.exists(newest["file_id"]) else None
        if file_id is None:
            raise ToolError(why)
        return tool_prepare_print_start(app, {"printer": alias, "file_id": int(file_id)})

    found = _reprint_download(app, alias, link, name)
    if found is None:
        return library_copy(f"Can't reprint: the file is no longer on {pretty} and Pygmy has no copy")
    path, data = found
    try:
        upload = {**inspect_3mf(data), "name": name}
    except ToolError:  # the copy on the printer is damaged (a P2S has served a file of zeros): the library copy prints the same job
        return library_copy(f"Can't reprint: the copy of {name} on {pretty} is damaged, and Pygmy has no copy")
    filaments = filaments_of(data)
    color = next((m[0] for f in filaments if (m := re.match(r"#[0-9A-Fa-f]{6}", f["color"]))), None)
    plate = sliced_plate(data)
    params = {"reprint": {"name": name, "path": path, "plate": plate, "filament": upload["filament"],
                          "filaments": filaments}}
    return start_sheet(app, alias, pid, upload, color, None, params, filaments=filaments,
                       thumb=plate_png(data, f"Metadata/plate_{plate}.png", True))


# --- Start ---

@registry.tool("confirm_print_start",
               "Avvia la stampa preparata, dopo il si' dell'utente sulla foto del piatto.",
               {**schema(**TOKEN, **KEY, **SLOTS), "required": ["printer", "token", "idempotency_key"]},
               control=True)
def tool_confirm_print_start(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    commands.require_support(app, alias, "start")
    slots = args.get("slots")
    extra = None
    if slots is not None and not isinstance(link_of(app.links, alias), MoonrakerLink):  # Klipper: one spool, nothing to choose
        params = commands.peek_token(app, args.get("token"), alias, "start")
        if params is not None:  # a bad token gets execute's usual refusal
            try:  # checked before the token is used: a refused choice keeps the sheet valid
                slots_feed(slots, token_filaments(app, params), read_status(app.links, alias))
            except ValueError as err:
                raise ToolError(f"Can't start on {alias}: {err}") from None
            extra = {"slots": slots}  # checked again at send time, against the AMS of that moment
    elif slots is None and not isinstance(link_of(app.links, alias), MoonrakerLink):
        params = commands.peek_token(app, args.get("token"), alias, "start")
        filaments = token_filaments(app, params) if params is not None else []
        raw = read_status(app.links, alias) if len(filaments) >= 2 else {}
        if onboard.ams_trays(raw.get("ams")):
            try:  # what the start will send; the token stays valid: load the spool or pick the slots and confirm again
                multi_feed_tuple(filaments, raw, params.get("file_id") is not None and stored_feed(app, params["file_id"]) or None)
            except ValueError as err:
                raise ToolError(f"Can't start on {alias}: {err}") from None
    app.axes.pop(alias, None)
    return commands.command_reply(commands.execute(app, alias, "start", None, args.get("idempotency_key"), token=args.get("token"), extra=extra))
