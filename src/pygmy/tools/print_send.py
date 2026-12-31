"""How a confirmed start reaches the printer: the upload, the spools of each brand, and what to say when it did not start.

Only `core/commands.py` calls this, from `execute`, with the printer already locked. Nothing is ever sent twice:
an `ftps.UploadError` means nothing was started, any other failure leaves the lock.
"""
import inspect
import io
import re
import time
import zipfile

import ftps
import library
import onboard
import preview
from core.lookup import link_of, read_status
from errors import ToolError
from moonraker_link import MoonrakerLink
from printer_link import check_fingerprint, supports_flow_cali
from threemf import sliced_plate
from tools.filament import (
    chosen_feed, feed_for, load_upload, multi_feed_tuple, slots_feed, token_filaments, upload_color, upload_filaments,
)
from tools.files import invalidate_printer_files, record_print
from tools.options import flow_cali
from tools.print_start import stored_feed
from tools.requests import pop_queued


def start_klipper(link, name, data):
    """Upload and start. A sliced 3MF is unpacked to its plate's G-code; a plain .gcode goes as it is."""
    if data[:2] == b"PK":
        plate = sliced_plate(data)
        try:
            images = preview.plate_images(data, plate)  # Fluidd and KlipperScreen read the thumbnail from the G-code header
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                data = preview.klipper_gcode(z.read(f"Metadata/plate_{plate}.gcode"), images)
        except KeyError:
            raise ftps.UploadError("This 3MF has no G-code: slice it for this printer") from None
        name = name.removesuffix(".3mf").removesuffix(".gcode") + ".gcode"
    try:
        link.upload(name, data)
    except (OSError, ValueError) as err:
        raise ftps.UploadError(f"upload a Moonraker fallito: {err}") from None  # nothing sent yet
    if not link.start_print(name):  # not sent means not retried: the lock stays and recheck decides
        raise ToolError("Comando non partito")


def send_reprint(app, alias, job, raw, slots=None):
    """Start a file already on the printer: no upload. A not-sent start is not retried: the lock stays and recheck decides."""
    link = link_of(app.links, alias)
    if isinstance(link, MoonrakerLink):
        if not link.start_print(job["path"]):
            raise ToolError("Comando non partito")
        return
    filaments = job["filaments"]
    feed = None  # None: the external spool, like the library path
    try:
        if slots is not None:  # the spools the user picked on the sheet
            feed = slots_feed(slots, token_filaments(app, {"reprint": job}), raw)
        elif onboard.ams_trays(raw.get("ams")):
            if len(filaments) >= 2:
                feed = multi_feed_tuple(filaments, raw)
            else:
                color = next((m[0] for f in filaments if (m := re.match(r"#[0-9A-Fa-f]{6}", f["color"]))), None)
                feed = (feed_for({"filament": job["filament"]}, raw, color)[0],)
    except ValueError as err:
        raise ftps.UploadError(str(err)) from None  # nothing sent yet
    mode = flow_cali(app, alias) if supports_flow_cali(getattr(link, "snapshot", dict)() or {}) else "auto"
    kw = {"flow_cali": mode} if "flow_cali" in inspect.signature(link.start_print).parameters else {}
    if not link.start_print(job["path"], feed or (254,), job["plate"], **kw):
        raise ToolError("Comando non partito")


def start_not_seen_note(app, alias, params):
    """Say what the printer did with a start it never ran, instead of a bare "outcome unknown"."""
    try:
        raw = read_status(app.links, alias)
        sent = (params.get("reprint") or {}).get("name") or load_upload(app, params.get("file_id"))["name"] if isinstance(params, dict) else None
    except (ToolError, KeyError):
        return ""
    state = raw.get("state")
    if state not in ("IDLE", "FINISH", "FAILED"):
        return ""
    note = f"the printer is still {state}: it did not start the job"
    if sent and raw.get("subtask_name") == sent.replace(".3mf", "").replace(".gcode", ""):
        note = f"the printer received the job but went back to {state} without loading the file: it rejected the file"
    if raw.get("print_error"):
        note += f" (print error {raw['print_error']})"
    try:
        reply = getattr(link_of(app.links, alias), "start_reply", None)
    except ToolError:
        reply = None
    if isinstance(reply, dict) and time.time() - reply.get("at", 0) < 120 and reply.get("result") not in (None, "success"):
        note += f' The printer answered the start with result "{reply["result"]}"'
        if reply.get("reason"):
            note += f" (reason: {reply['reason']})."
        elif reply["result"] == "fail":
            note += " and gave no reason."
        else:
            note += "."
    return note


def send_start(app, alias, params, raw):
    """Upload the file to the printer and start it."""
    if params.get("reprint"):
        return send_reprint(app, alias, params["reprint"], raw, params.get("slots"))
    row = app.db.execute("SELECT u.name FROM uploads u WHERE file_id=?", (params["file_id"],)).fetchone()
    if row is None:
        raise ftps.UploadError("file non più presente in Pygmy: ricaricalo")
    try:
        data = library.read(params["file_id"])
    except FileNotFoundError:
        raise ftps.UploadError("file non più presente in Pygmy: ricaricalo") from None
    link = link_of(app.links, alias)
    if isinstance(link, MoonrakerLink):  # Klipper: plain G-code over HTTP, no AMS, no FTPS
        return start_klipper(link, row[0], data)
    feed = None  # None: the external spool, the A1's path unchanged
    overridden = params.get("slots") is not None  # the spools the user picked on the sheet win over Print now's
    filaments = upload_filaments(app, params["file_id"])
    multi = not overridden and len(filaments) >= 2 and bool(onboard.ams_trays(raw.get("ams")))
    try:
        picked = None if overridden or multi else chosen_feed(app, params["file_id"], raw)
        if overridden:
            feed = slots_feed(params["slots"], token_filaments(app, params), raw)
    except ValueError as err:
        raise ftps.UploadError(str(err)) from None  # nothing sent yet
    if overridden:
        pass  # feed is the user's choice
    elif multi:
        try:  # the sheet's mapping: a saved pick that is external or stale falls back to the AMS
            feed = multi_feed_tuple(filaments, raw, stored_feed(app, params["file_id"]))
        except ValueError as err:
            raise ftps.UploadError(str(err)) from None  # nothing sent yet
    elif picked is not None:
        feed = picked if any(i != 254 for i in picked) else None  # all external: the plain path
    elif onboard.ams_trays(raw.get("ams")):
        try:
            feed = (feed_for(load_upload(app, params["file_id"]), raw, upload_color(app, params["file_id"]))[0],)
        except ValueError as err:
            raise ftps.UploadError(str(err)) from None  # nothing sent yet
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    ftps.upload(link.host, link.access_code, row[0], data, check_cert=pin)
    # Not sent means not retried: the lock stays and recheck decides.
    plate = sliced_plate(data)
    mode = flow_cali(app, alias) if supports_flow_cali(getattr(link, "snapshot", dict)() or {}) else "auto"
    # Only links that know the setting get it (Moonraker's start_print has no such argument).
    kw = {"flow_cali": mode} if "flow_cali" in inspect.signature(link.start_print).parameters else {}
    started = (link.start_print(row[0], feed or (254,), plate, **kw) if plate != 1
               else link.start_print(row[0], feed, **kw) if feed
               else link.start_print(row[0], **kw))
    if not started:
        raise ToolError("Comando non partito")


def record_start(app, alias, params):
    """The start was sent: remembered even when the printer has not confirmed it yet."""
    fid = params.get("file_id") if isinstance(params, dict) else None
    row = app.db.execute("SELECT name FROM uploads WHERE file_id=?", (fid,)).fetchone() if fid is not None else None
    reprint = params.get("reprint") if isinstance(params, dict) else None
    record_print(app, alias, reprint["name"] if reprint else row[0] if row else (str(fid) if fid is not None else ""), fid)
    if reprint:
        invalidate_printer_files(app, alias)


def start_confirmed(app, alias, params):
    """The printer runs the file: it leaves the queue."""
    fid = params.get("file_id") if isinstance(params, dict) else None
    if fid is not None:
        pop_queued(app, alias, fid)
