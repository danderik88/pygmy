#!/usr/bin/env python3
"""MCP server for Bambu printers on the LAN: JSON-RPC over HTTP, stdlib only.

Results are built from allowlisted fields, so serial, IP and tokens cannot leak.
Commands exist only with PYGMY_MCP_CONTROL=1. Each one has a state precondition and
an observed outcome; an unclear outcome locks the printer until `recheck`.
"""
# ponytail: no MCP SDK, these tools need neither SSE nor sessions; adopt it if streaming is ever needed.
import base64
import gzip
import hashlib
import hmac
import io
import inspect
import json
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))  # Sibling modules, on the CT and in tests.
from printer_link import PUSHALL, PrinterLink, as_int, build_command, check_fingerprint, supports_flow_cali, with_sequence  # noqa: E402
from moonraker_link import MoonrakerLink, SPEED_PERCENT  # noqa: E402
import announce  # noqa: E402
import camera  # noqa: E402
import spaghetti  # noqa: E402
import devices  # noqa: E402
import ftps  # noqa: E402
import go2rtc  # noqa: E402
import ha_mqtt  # noqa: E402
import notify  # noqa: E402
import onboard  # noqa: E402
import preview  # noqa: E402
import slicer  # noqa: E402
import fetch  # noqa: E402
import library  # noqa: E402

CFG = {}


def env_public_url(env=None):
    """The secure https address tailscale.sh publishes, or empty: the app offers a one-tap switch to it."""
    env = os.environ if env is None else env
    return (env.get("PYGMY_PUBLIC_URL") or "").strip().rstrip("/")


LINKS = {}
DB = None
DB_PATH = None  # state.db, for threads that open their own connection
NOTIFIER = None
# ponytail: one lock for all printers, so a slow command delays the others by up to the timeout. Per-printer locks if that hurts.
COMMAND_LOCK = threading.Lock()
# Wakes the print-now worker when a server-engine request appears or its queue state changes.
SLICE_WAKE = threading.Event()
# Photo id -> (expiry, jpeg). In memory on purpose: a photo must not outlive its confirm token.
PHOTOS = {}
# (printer, job) -> {"png": base64|None, "name": job}: the app polls this on the Status tab, one fetch per job.
PREVIEWS = {}
# (printer, job) -> (objects, png, note) of the Bambu job: read once from the file, dropped when the printer's job changes.
OBJECTS_CACHE = {}
# (printer, job) -> ids Pygmy sent to skip; merged with what the printer reports (s_obj).
SKIPPED = {}
MAX_BODY = 1 << 20
MAX_UPLOAD = 100 << 20
MAX_METADATA = 8 << 20
DEFAULT_PROTOCOL = "2025-06-18"
TOKEN_TTL_S = 120
APP_PAGE = Path(__file__).with_name("app.html")
STATIC = {"/sw.js": ("text/javascript; charset=utf-8", "sw.js"),
          "/manifest.json": ("application/manifest+json", "manifest.json"),
          "/icon-192.png": ("image/png", "icon-192.png"),
          "/icon-512.png": ("image/png", "icon-512.png")}
POLL_S = 0.25
DEFAULT_TIMEOUT_S = 15
UNKNOWN = "esito non osservato: usa recheck, nessun reinvio automatico"
# Typical g/cm3, used only when the slicer profile says 0 (OrcaSlicer 2.4.2 CLI). The result is an estimate.
TYPICAL_DENSITY = {"PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21}

STATUS_FIELDS = (
    "connected", "state", "subtask_name", "progress", "remaining_time", "layer_num",
    "total_layers", "temperatures", "door_open", "speed_level", "chamber_light", "lights", "print_error",
    "stage", "prepare_percent", "fans", "xcam", "options",
    "speed_percent", "heatbreak_fan", "print_source", "pressure_advance", "nozzle_diameter",
    "nozzle_type", "wifi_signal", "sd_card", "filament_sensor", "tray_now", "ams_status",
    "firmware_update", "timelapse", "camera_recording", "plate_detection", "diagnostics",
    "firmware_version", "nozzles",
)
SEVERITY = {0: "non valido", 1: "errore (stampa ferma)", 2: "avviso (stampa in pausa)", 3: "notifica"}
# Filament-path prompts seen on the real A1: a person has to look or act. Anything else counts as safety.
# ponytail: exact codes only, add new ones as they are seen; a code answerable by the agent needs an answer tool first.
HANDS_ON_HMS = {(7, "0x20002"), (7, "0x8006"), (7, "0x8007")}
NO_FILAMENT_TRAY = 255
# Bambu gcode_state values; `from` is the precondition, `to` the observed outcome.
ACTIONS = {
    "pause": {"from": ("RUNNING",), "to": ("PAUSE",)},
    "resume": {"from": ("PAUSE",), "to": ("RUNNING",)},
    "ignore": {"from": ("PAUSE",), "to": ("RUNNING",)},
    "stop": {"from": ("RUNNING", "PAUSE", "PREPARE"), "to": ("FAILED", "IDLE", "FINISH")},
    "temperature": {"from": None, "to": None},
    "start": {"from": ("IDLE", "FINISH", "FAILED"), "to": ("PREPARE", "RUNNING")},
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (key TEXT PRIMARY KEY, printer TEXT, action TEXT, params TEXT, outcome TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS locks (printer TEXT PRIMARY KEY, key TEXT);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, printer TEXT, action TEXT, params TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS uploads (file_id INTEGER PRIMARY KEY, name TEXT, model TEXT, nozzle TEXT, filament TEXT, time_s INTEGER, weight_g REAL);
CREATE TABLE IF NOT EXISTS files (file_id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key));
CREATE TABLE IF NOT EXISTS print_requests (id INTEGER PRIMARY KEY, printer TEXT, url TEXT, created REAL, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS queue (id INTEGER PRIMARY KEY, printer TEXT, file_id INTEGER, own INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS models (request_id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS prints (id INTEGER PRIMARY KEY, printer TEXT, name TEXT, source TEXT, file_id TEXT, started REAL, result TEXT, closed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS error_codes (printer TEXT, code TEXT, description TEXT, first_seen REAL, last_seen REAL, count INTEGER, PRIMARY KEY (printer, code));
"""


class ToolError(Exception):
    """Message safe to show to the agent."""


def printer_id(args):
    alias = args.get("printer")
    if alias not in CFG["printers"]:
        raise ToolError("Unknown printer. Valid names: " + ", ".join(sorted(CFG["printers"])))
    return CFG["printers"][alias]


def as_text(data):
    return [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]


def link_of(alias):
    if alias not in LINKS:
        raise ToolError(f"Collegamento diretto con {alias} non disponibile")
    return LINKS[alias]


def alias_of(pid):
    return next(alias for alias, known in CFG["printers"].items() if known == pid)


def read_status(alias):
    return link_of(alias).snapshot()


def status_of(args):
    printer_id(args)  # Rejects unknown aliases.
    return read_status(args["printer"])


LAST_STATE = {}
ENDED, STARTED = ("FINISH", "FAILED"), ("PREPARE", "RUNNING")


def track_plate(alias, state, name=None):
    """Pygmy owns "plate to clear": on when a print ends, off when the next one starts or someone clears it.

    The printer does not report it. A restart forgets the previous state, so no plate edge is invented after one.
    `name` is the job the printer reports now; it decides which history row the end belongs to.
    """
    prev, LAST_STATE[alias] = LAST_STATE.get(alias), state
    if prev == state:
        return
    if not (prev in ("RUNNING", "PAUSE") and state in ("RUNNING", "PAUSE")):
        forget_objects(alias)  # a print run starts or ends: its object list and skipped ids are over
    if state in ENDED and prev in (None, "PREPARE", "RUNNING", "PAUSE"):
        finish_print(alias, "ok" if state == "FINISH" else "failed", name)  # Klipper states map to the same words
    if prev is None:
        return
    if prev in ("RUNNING", "PAUSE") and state in ENDED:
        set_plate_pending(alias, True)
    elif state in STARTED and prev not in ("RUNNING", "PAUSE", "PREPARE"):
        set_plate_pending(alias, False)


def _job_key(name):
    """A job name as the printer and the library spell it differently: no case, no .gcode/.3mf tail."""
    name = (name or "").strip().lower()
    while True:
        for tail in (".gcode.3mf", ".3mf", ".gcode"):
            if name.endswith(tail):
                name = name[:-len(tail)]
                break
        else:
            return name


def record_print(printer, name, file_id):
    """Remember a print Pygmy started; the result is filled in when the printer reports the end.

    Older open rows are retired with an unknown result: they can never take a later print's end.
    """
    with DB:
        DB.execute("UPDATE prints SET closed=1 WHERE printer=? AND closed=0", (printer,))
        cur = DB.execute("INSERT INTO prints (printer, name, source, file_id, started, result, closed) VALUES (?,?,?,?,?,NULL,0)",
                         (printer, name, "pygmy", None if file_id is None else str(file_id), time.time()))
    return cur.lastrowid


def finish_print(printer, result, name):
    """Close the newest open row of this printer that is the job which ended; no match, no change."""
    if not name:
        return
    with DB:
        for row_id, row_name in DB.execute("SELECT id, name FROM prints WHERE printer=? AND closed=0 ORDER BY id DESC",
                                           (printer,)).fetchall():
            if _job_key(row_name) == _job_key(name):
                DB.execute("UPDATE prints SET result=?, closed=1 WHERE id=?", (result, row_id))
                return


def reachable_file_ids():
    """The library files a reprint can reach: the newest row per (printer, job) within each printer's newest 500, as integers."""
    out = set()
    for (printer,) in DB.execute("SELECT DISTINCT printer FROM prints").fetchall():
        seen = set()
        for h in print_history(printer, 500):  # newest first
            key = _job_key(h["name"])
            if key in seen:
                continue
            seen.add(key)
            try:
                out.add(int(h["file_id"]))
            except (TypeError, ValueError):
                pass
    return out


def history_file_ints():
    """history_file_ids as the integers the library names its files by; a non-numeric id is skipped."""
    out = set()
    for i in history_file_ids():
        try:
            out.add(int(i))
        except ValueError:
            pass
    return out


def print_history(printer, limit):
    rows = DB.execute("SELECT name, started, result, file_id FROM prints WHERE printer=? ORDER BY id DESC LIMIT ?",
                      (printer, limit)).fetchall()
    return [dict(zip(("name", "started", "result", "file_id"), r)) for r in rows]


PRINTER_FILES = {}  # alias -> {"files", "error", "at", "gen", "running", "run", "started"}: the printer-side listing, read in the background
PF_LOCK = threading.Lock()
FTPS_LOCKS = {}  # alias -> Lock: one FTPS session at a time per printer (the listing read and a reprint download)
FTPS_LOCKS_GUARD = threading.Lock()
FTPS_WAIT = 15  # seconds a reprint download waits for the printer's FTPS lock


def ftps_lock(alias):
    with FTPS_LOCKS_GUARD:
        return FTPS_LOCKS.setdefault(alias, threading.Lock())
PF_DEAD = 120  # seconds after which a read that has not returned is treated as dead and a new one may start
PF_TTL = 60  # seconds a listing counts as fresh; a stale one is still served while it refreshes


def PF_SPAWN(fn):  # noqa: N802 - a seam: tests run the read when they choose
    thread = threading.Thread(target=fn, name="printer-files", daemon=True)
    thread.start()
    return thread


def invalidate_printer_files(printer):
    """The next printer_files call refreshes (it still serves the old listing meanwhile); a read already running does not count."""
    with PF_LOCK:
        cached = PRINTER_FILES.get(printer)
        if cached is not None:
            cached["at"], cached["gen"] = 0, cached["gen"] + 1


def _read_bambu_files(link, alias):
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    return [{"name": f["name"], "path": f["path"], "when": f["mtime"], "result": None, "on_printer": True}
            for f in ftps.list_files(link.host, link.access_code, check_cert=pin)]


def _read_klipper_files(link):
    """Moonraker's own job history, marked with whether the file is still in gcodes."""
    try:
        jobs = link._request("GET", "/server/history/list", limit=50, order="desc")["result"]["jobs"]
        there = {f["path"] for f in link._request("GET", "/server/files/list", root="gcodes")["result"]}
    except (urllib.error.URLError, OSError, ValueError, KeyError, TypeError) as err:
        raise ToolError(f"Moonraker did not answer: {err}") from err
    outcome = {"completed": "ok", "error": "failed", "cancelled": "failed"}
    return [{"name": j["filename"], "path": j["filename"] if j["filename"] in there else None,
             "when": j.get("end_time") or j.get("start_time") or 0, "result": outcome.get(j.get("status")),
             "on_printer": j["filename"] in there} for j in jobs if j.get("filename")]


def _refresh_printer_files(alias, gen, run):
    files = error = None
    try:
        link = link_of(alias)
        if isinstance(link, MoonrakerLink):
            files = _read_klipper_files(link)
        else:
            with ftps_lock(alias):
                files = _read_bambu_files(link, alias)
    except (ToolError, ftps.FtpError) as err:
        error = str(err) or type(err).__name__
    except Exception as err:  # The thread must always end; the page says only that and the class, the traceback goes to the log.
        traceback.print_exc()
        error = f"unexpected error ({type(err).__name__})"
    with PF_LOCK:
        cached = PRINTER_FILES.get(alias)
        if cached is None or cached.get("run") != run:
            return  # The printer was removed, or this read was given up as dead and a newer one owns the entry.
        cached["running"] = False
        cached["error"] = error
        if files is not None:
            cached["files"] = files
        cached["at"] = time.time() if cached["gen"] == gen else 0


def _printer_files_state(alias):
    """(listing or None, error or None, reading); starts a background read when the listing is missing or stale."""
    with PF_LOCK:
        cached = PRINTER_FILES.setdefault(alias, {"files": None, "error": None, "at": 0, "gen": 0, "running": False,
                                                  "run": 0, "started": 0})
        cached.setdefault("run", 0)  # an entry seeded by a test or by older code may lack them
        cached.setdefault("started", 0)
        now = time.time()
        alive = cached["running"] and now - cached["started"] <= PF_DEAD  # a read that hangs is given up after PF_DEAD
        start = not alive and now - cached["at"] > PF_TTL
        gen = cached["gen"]
        if start:
            cached.update(running=True, run=cached["run"] + 1, started=now)
        run = cached["run"]
        state = (cached["files"], cached["error"], cached["running"])
    if start:
        try:
            PF_SPAWN(lambda: _refresh_printer_files(alias, gen, run))
        except Exception:  # No thread: say so; the next call tries again.
            traceback.print_exc()
            with PF_LOCK:
                if cached["run"] == run:
                    cached["running"] = False
            return state[0], "could not start a background read", False
    return state


def tool_printer_files(args):
    """A printer's recent files, newest first: its own listing merged with what Pygmy printed there."""
    printer_id(args)
    alias = args["printer"]
    limit = args.get("limit", 5)
    if type(limit) is not int or limit < 0:
        raise ToolError("limit must be a whole number, 0 or more (0 lists everything)")
    name = app_names_models()[0].get(alias, alias)
    listing, error, reading = _printer_files_state(alias)
    note = f"Could not read the files on {name}: {error}" if error else (
        f"Reading the files on {name}\u2026" if listing is None and reading else None)
    merged = {}
    for f in listing or []:
        mine = merged.get(_job_key(f["name"]))
        if mine is None or f["when"] > mine["when"]:
            merged[_job_key(f["name"])] = {**f, "file_id": None}
    seen = set()
    for h in print_history(alias, 500):  # newest first: the first row of a name is its latest run
        key = _job_key(h["name"])
        if key in seen:
            continue
        seen.add(key)
        found = merged.get(key)
        if found is not None:
            found.update(file_id=h["file_id"], result=found["result"] or h["result"], when=max(found["when"], h["started"]))
        elif listing is None or (h["file_id"] and library.exists(h["file_id"])):
            # Only history is known (the printer was not read, or the file left it): a library copy keeps it printable.
            merged[key] = {"name": h["name"], "path": None, "when": h["started"], "result": h["result"],
                           "on_printer": False, "file_id": h["file_id"]}
    rows = sorted((f for f in merged.values() if f["on_printer"] or f["file_id"] is not None or listing is None),
                  key=lambda f: f["when"], reverse=True)
    keys = ("name", "path", "when", "result", "on_printer", "file_id")
    return as_text({"files": [{k: f[k] for k in keys} for f in (rows[:limit] if limit else rows)], "note": note,
                    "reading": bool(reading)})  # also while a stale listing is served: the app asks again


THUMB_V = 2  # bumped when the picked picture changes: older cached pictures are not reused (pruned by THUMB_CAP)
THUMB_CAP = 20 * 1024 * 1024  # bytes of cached file thumbnails; the oldest go first


def thumbs_dir():
    """Next to the library folder (Pygmy's data dir), so a test's temp dir holds it too."""
    return Path(library.FOLDER).parent / "thumbs"


def prune_thumbs():
    files = []
    for f in thumbs_dir().glob("*.b64"):
        try:
            st = f.stat()
        except OSError:
            continue
        files.append((st.st_mtime, st.st_size, f))
    total = sum(size for _m, size, _f in files)
    for _m, size, f in sorted(files, key=lambda t: t[0]):
        if total <= THUMB_CAP:
            break
        try:
            f.unlink()
            total -= size
        except OSError:
            pass


def _thumb_of_3mf(data):
    return plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", True)


def _thumb_pick(names):
    """Same picture as _thumb_of_3mf, chosen from the zip's names alone (None: none there, the preview needs the whole file)."""
    num = next((m[1] for n in names if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))), "1")
    want = f"Metadata/plate_{int(num)}.png"
    return want if want in names else next((n for n in names if re.fullmatch(r"Metadata/plate_\d+\.png", n)), None)


def _thumb_from_printer(link, path, pin):
    """(png, how, bytes read) of a printer file, reading only as far as the picture.

    Bambu writes the plate pictures first, then plate_N.json files (plate_1.json even when another plate is sliced,
    so they do not say which), the 3D model (can be many MB) and Metadata/plate_N.gcode of the sliced plate: the read
    stops at the model when there is a single picture, else at the G-code. Files laid out otherwise are read whole
    (how says why)."""
    plate = re.compile(r"Metadata/plate_(\d+)\.(gcode)")
    walk = ftps.ZipWalk(keep=lambda n: re.fullmatch(r"Metadata/plate_\d+\.png", n) is not None,
                        stop_at=lambda n: plate.fullmatch(n) is not None or n.startswith("3D/"))
    found = []

    def enough(block):
        walk.feed(block)
        while walk.halted and not found:
            m = plate.fullmatch(walk.halted)
            pics = [n for n in walk.names if re.fullmatch(r"Metadata/plate_\d+\.png", n)]
            want = f"Metadata/plate_{int(m[1])}.png" if m else pics[0] if len(pics) == 1 else None
            if want not in walk.kept and m and m[2] == "gcode":
                want = _thumb_pick(walk.names)  # same choice as for a whole file
            if want in walk.kept:
                found.append(walk.kept[want])
                return True
            if m and m[2] == "gcode":
                walk.error = f"no {want or 'plate picture'} before the G-code"
                return False
            walk.resume()
        return False

    data, stopped = ftps.read_until(link.host, link.access_code, path, enough, check_cert=pin)
    if stopped:
        return (base64.b64encode(found[0]).decode() if len(found[0]) < 2_000_000 else None), "range", len(data)
    return _thumb_of_3mf(data), f"full ({walk.error or 'no G-code in the file'})", len(data)


def tool_printer_file_thumb(args):
    """Plate picture of one file in the Files popup: from the printer, else from Pygmy's copy. Never raises for a missing picture."""
    printer_id(args)
    alias = args["printer"]
    path, file_id = args.get("path"), args.get("file_id")
    if file_id is not None:
        if type(file_id) is not int:
            raise ToolError("No such file")
        key = f"{alias}\0lib\0{file_id}\0{THUMB_V}"
    elif isinstance(path, str) and path.strip() and not any(ord(c) < 32 for c in path):
        listing = (PRINTER_FILES.get(alias) or {}).get("files") or []
        mtime = next((f["when"] for f in listing if f.get("path") == path), 0)
        key = f"{alias}\0{path}\0{mtime}\0{THUMB_V}"
    else:
        raise ToolError("Say which file: a path or a file_id")
    cache = thumbs_dir() / (hashlib.sha1(key.encode()).hexdigest() + ".b64")
    try:
        png = cache.read_text()
        print(f"thumb {alias} {(path or f'#{file_id}').rsplit('/', 1)[-1]}: cache {len(png)} B in 0.0 s", file=sys.stderr, flush=True)
        return as_text({"png": png, "note": None})
    except OSError:
        pass
    name = app_names_models()[0].get(alias, alias)
    png = note = None
    try:
        if file_id is not None:
            png = _thumb_of_3mf(library.read(file_id))
        else:
            link = link_of(alias)
            if isinstance(link, MoonrakerLink):
                raw = link.thumbnail(path)
                png = base64.b64encode(raw).decode() if raw else None
            else:
                pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
                lock = ftps_lock(alias)
                if not lock.acquire(timeout=FTPS_WAIT):
                    raise ToolError(f"{name} is busy reading its files")
                started = time.monotonic()
                try:
                    png, how, size = _thumb_from_printer(link, path, pin)
                finally:
                    lock.release()
                print(f"thumb {alias} {path.rsplit('/', 1)[-1]}: {how} {size} B in {time.monotonic() - started:.1f} s",
                      file=sys.stderr, flush=True)
        if png is None:
            note = "This file has no picture"
    except OSError as err:  # library copy gone
        note = f"Could not read the file: {err.strerror or type(err).__name__}"
    except ftps.NotFoundError:
        note = f"The file is no longer on {name}"
    except (ftps.FtpError, ToolError) as err:
        note = f"Could not read the file from {name}: {err}"
    except Exception as err:  # noqa: BLE001 - a picture is never worth an error
        traceback.print_exc()
        note = f"Could not get the picture ({type(err).__name__})"
    if png:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(png)
            prune_thumbs()
        except OSError:
            pass
    return as_text({"png": png, "note": note})


def history_file_ids():
    if DB is None:
        return set()
    return {r[0] for r in DB.execute("SELECT DISTINCT file_id FROM prints WHERE file_id IS NOT NULL").fetchall()}


def set_plate_pending(alias, on):
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'plate_pending', ?)", (alias, "1" if on else "0"))


def tool_plate_cleared(args):
    printer_id(args)
    set_plate_pending(args["printer"], False)
    return as_text({"printer": args["printer"], "awaiting_plate_clear": False})


def watch_plates():
    """Every 5 s: the plate flag must not depend on someone polling."""
    while True:
        for alias in list(LINKS):
            try:
                snap = link_of(alias).snapshot()
                track_plate(alias, str(snap.get("state") or "").upper() or None, snap.get("subtask_name"))
            except Exception as err:  # The next round tries again.
                print(f"piatto {alias}: {err}", file=sys.stderr, flush=True)
        time.sleep(5)


AUTO_OFF_MODES = ("off", "end", "5", "15", "30", "60")  # "end" = cut as soon as a finished print sits idle
HOT_C = 50
POWER_WATCH = {}  # alias -> {"idle_since", "seen_print", "cut_at", "why"}: the timer lives in the server, not the app


def auto_off_get(alias):
    """This printer's auto power off mode; off unless the user chose one in its Options."""
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='auto_off'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):
        return "off"
    return row[0] if row and row[0] in AUTO_OFF_MODES else "off"


def tool_set_auto_off(args):
    """Choose when this printer's power relay is cut by itself (printers with a power accessory only)."""
    printer_id(args)
    alias, value = args["printer"], args.get("value")
    if not any(a["kind"] == "power" and a["printer"] == alias for a in accessories_load()):
        raise ToolError(f"{alias} has no power accessory: add one in Options first")
    if value not in AUTO_OFF_MODES:
        raise ToolError("value must be one of: " + ", ".join(AUTO_OFF_MODES))
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'auto_off', ?)", (alias, value))
    POWER_WATCH.pop(alias, None)
    return as_text({"printer": alias, "auto_off": value})


def auto_off_due(mode, idle_since, now, hot, drying, error, power):
    """(cut, reason): should the relay be cut now. Pure, so the timer rules are tested without a clock."""
    if mode not in AUTO_OFF_MODES or mode == "off":
        return False, "auto power off is off"
    if power != "on":
        return False, "the printer's power is not on"
    if idle_since is None:
        return False, "the printer is not idle"
    if error:
        return False, "the printer has an error waiting"
    if drying:
        return False, "an AMS is drying"
    if hot:
        return False, "the nozzle or bed is still hot"
    wait = 0 if mode == "end" else int(mode) * 60
    if now - idle_since < wait:
        return False, f"idle for less than {wait // 60} min"
    return True, "idle long enough" if wait else "the print is finished"


def _power_log(watch, why):
    if watch.get("why") != why:  # once per change: a tick every 15 s must not flood the log
        watch["why"] = why
        print(f"auto power off: {why}", file=sys.stderr, flush=True)


def power_tick(now):
    """One round of auto power off for every printer that has a mode set."""
    for alias in list(CFG["printers"]):
        mode = auto_off_get(alias)
        acc = next((a for a in accessories_load() if a["kind"] == "power" and a["printer"] == alias), None)
        if mode == "off" or acc is None:
            POWER_WATCH.pop(alias, None)
            continue
        watch = POWER_WATCH.setdefault(alias, {"idle_since": None, "seen_print": False, "cut_at": None, "why": None})
        down = accessory_link_reason()
        if down:
            watch["idle_since"] = None
            _power_log(watch, f"{alias}: skipped, {down}")
            continue
        try:
            raw = status_of({"printer": alias})
        except Exception as err:  # a printer that does not answer: nothing to judge
            watch["idle_since"] = None
            _power_log(watch, f"{alias}: skipped, no status ({err})")
            continue
        power = power_state(alias)
        state = str(raw.get("state") or "").upper()
        if state in ("RUNNING", "PAUSE", "PREPARE"):
            watch["seen_print"], watch["saw_off"] = True, False
        elif state in ("FINISH", "FAILED") and not watch.get("saw_off"):
            # A finished state counts too: a restart must not forget the print. Not right after the relay came
            # back on (saw_off): the printer may still report the last print's FINISH.
            watch["seen_print"] = True
        busy = state in ("RUNNING", "PAUSE", "PREPARE") or raw.get("connected") is not True or power != "on" \
            or DB.execute("SELECT 1 FROM locks WHERE printer=?", (alias,)).fetchone() is not None
        if busy:
            watch["idle_since"] = None
            if power != "on":
                watch["cut_at"] = None
                watch["seen_print"] = False  # the relay really went off: the next print starts afresh
                watch["saw_off"] = watch.get("saw_off") or power == "off"
        elif watch["idle_since"] is None:
            watch["idle_since"] = now
        temps = raw.get("temperatures") or {}
        hot = any(type(temps.get(k)) in (int, float) and temps[k] > HOT_C for k in ("nozzle", "bed"))
        drying = any(isinstance(u, dict) and u.get("drying") for u in raw.get("ams") or [])
        error = bool(raw.get("hms_errors") or raw.get("idle_error"))
        idle_since = watch["idle_since"] if (mode != "end" or watch["seen_print"]) else None
        if state == "FAILED":
            # The error text may still need reading, so a failed print is never cut. A print the user cancelled
            # blocks too, until the next print: accepted.
            _power_log(watch, f"{alias}: waiting, print failed, waiting for you")
            continue
        cut, why = auto_off_due(mode, idle_since, now, hot, drying, error, power)
        if not cut:
            _power_log(watch, f"{alias}: waiting, {why}")
            continue
        if watch["cut_at"] is not None and now - watch["cut_at"] < 120:
            continue  # the off is queued; Home Assistant has not reported it yet
        try:
            tool_accessory_command({"id": acc["id"], "action": "off"})
        except ToolError as err:
            _power_log(watch, f"{alias}: could not cut power, {err}")
            continue
        watch["cut_at"] = now
        print(f"auto power off: {alias} cut ({why})", file=sys.stderr, flush=True)


def watch_power():
    while True:
        try:
            power_tick(time.monotonic())
        except Exception as err:  # the next round tries again
            print(f"auto power off: {err}", file=sys.stderr, flush=True)
        time.sleep(15)


SPAGHETTI_RUNNING = False  # the detector thread is up: the app says so when it is not (Docker once lost it silently)
WATCHES = {}


def _switch_on(alias, key):
    """A per-printer Pygmy switch kept in settings; on unless the user switched it off in the app."""
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer=? AND key=?", (alias, key)).fetchone()
    except (AttributeError, sqlite3.Error):  # no database (status read in tests): the switch stays on
        return True
    return not row or row[0] != "off"


def spaghetti_watch_on(alias):
    """Pygmy's own spaghetti alarm (Obico), per printer; on unless the user switched it off in the app."""
    return _switch_on(alias, "pygmy_spaghetti")


def spaghetti_pause_on(alias):
    """Pause the print when the alarm turns to failure, per printer; on by default."""
    return _switch_on(alias, "pygmy_spaghetti_pause")


def start_photo_on(alias):
    """Plate photo in the print-start confirmation, per printer; on by default."""
    return _switch_on(alias, "pygmy_start_photo")


def _ams_map_load():
    """serial -> {alias, letter, model} the HA bridge last saw, kept across restarts."""
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer='*' AND key='ha_ams_map'").fetchone()
        return json.loads(row[0]) if row else {}
    except (AttributeError, sqlite3.Error, ValueError):
        return {}


def _ams_map_save(known):
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'ha_ams_map', ?)", (json.dumps(known),))


def ha_shared(alias):
    """Home Assistant may see this printer; on unless the user switched it off in the printer's Options."""
    return _switch_on(alias, "ha_share")


FLOW_CALI_MODES = ("auto", "on", "off")


def flow_cali(alias):
    """Flow Dynamics Calibration at print start; on unless the user chose otherwise in the app."""
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='pygmy_flow_cali'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):  # no database (status read in tests): the default applies
        return "on"
    return row[0] if row and row[0] in FLOW_CALI_MODES else "on"


def flow_cali_shown(alias, raw):
    """The firmware flag is not enough: the P1 start gcode has no flow calibration step at all."""
    try:
        model = str(load_profile(alias).get("model") or "")
    except ToolError:
        model = ""
    return is_bambu(alias) and supports_flow_cali(raw) and not model.startswith("P1")


def is_bambu(alias):
    return not isinstance(LINKS.get(alias), MoonrakerLink)  # no link yet (or in tests): not Klipper


def note_spaghetti(alias, watch):
    """Log every verdict change; keep the frame of each alarm to look at afterwards.
    A failure pauses the print once, when the printer's Pause on spaghetti option is on."""
    print(f"spaghetti {alias}: {watch.verdict} score={watch.score} error={watch.error}", file=sys.stderr, flush=True)
    if watch.verdict in ("warning", "failure") and watch.last_jpeg:
        folder = Path(os.environ.get("STATE_DIRECTORY") or ".") / "spaghetti"
        folder.mkdir(exist_ok=True)
        (folder / f"{alias}-{time.strftime('%Y%m%d-%H%M%S')}-{watch.verdict}.jpg").write_bytes(watch.last_jpeg)
    # watch.paused: None (not tried this print), True (paused), False (tried, the pause did not go through).
    if (watch.verdict == "failure" and not watch.muted and watch.state_of() == "RUNNING"
            and spaghetti_pause_on(alias) and getattr(watch, "paused", None) is None):
        watch.paused = True  # at once to the notifier, so its spaghetti alert says the print was paused
        try:  # the same path as the pause tool: Bambu MQTT and Moonraker both
            require_support(alias, "pause")
            reply = execute(alias, "pause", {}, secrets.token_urlsafe(16))
            watch.paused = reply.get("outcome") == "confirmed"
            if not watch.paused:
                print(f"spaghetti {alias}: pause {reply.get('outcome')}: {reply.get('detail')}", file=sys.stderr, flush=True)
        except Exception as err:  # a failed pause is logged; the alarm still notifies
            watch.paused = False
            print(f"spaghetti {alias}: pause failed: {err}", file=sys.stderr, flush=True)


def latest_frame(alias, max_age_s=5.0):
    """The camera's latest frame, pixels already upright for consumers that ignore EXIF (Obico, phones)."""
    try:
        jpeg = feed_of(alias).latest(max_age_s=max_age_s)
    except (ToolError, camera.CameraError):
        return None
    # Obico ignores the EXIF Orientation tag: hand it the pixels already turned. Same bytes go to
    # Obico, to spaghetti.stash and to the saved warning frame.
    link = LINKS.get(alias)  # the feed just read the webcam list: its cached flip is current, no extra request
    return camera.upright(jpeg, camera.exif_orientation(*link.cam_flip) if isinstance(link, MoonrakerLink) else 1)


def test_frame(alias):
    """spaghetti/test-<alias>.jpg in the state folder stands in for the camera while it exists:
    a way to try Pause on spaghetti from afar. Delete the file to go back to the camera."""
    path = Path(os.environ.get("STATE_DIRECTORY") or ".") / "spaghetti" / f"test-{alias}.jpg"
    try:
        return path.read_bytes()
    except OSError:
        return None


def watch_spaghetti():
    """During prints, ask Obico about the latest frame every PYGMY_OBICO_INTERVAL_S. Report, and pause
    on a failure when the printer's Pause on spaghetti option is on. Never resume."""
    def state_of(alias):
        return str(link_of(alias).snapshot().get("state") or "").upper()

    def detect(jpeg):
        url = f"{CFG['obico_frame_base']}/obico/{spaghetti.stash(jpeg)}.jpg"
        return spaghetti.ask_obico(CFG["obico_url"], CFG["obico_token"], url)

    while True:
        for alias in list(LINKS):
            if not spaghetti_watch_on(alias):
                WATCHES.pop(alias, None)
                continue
            watch = WATCHES.setdefault(alias, spaghetti.Watch(
                lambda a=alias: state_of(a), lambda a=alias: test_frame(a) or latest_frame(a), detect, CFG["obico_sensitivity"],
                lambda a=alias: link_of(a).snapshot().get("progress")))
            before = watch.verdict
            try:
                watch.tick()
                if watch.verdict != before:
                    note_spaghetti(alias, watch)
            except Exception as err:  # The next round tries again.
                print(f"spaghetti {alias}: {err}", file=sys.stderr, flush=True)
        time.sleep(CFG["obico_interval_s"])


def plate_clear_pending(alias):
    row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='plate_pending'", (alias,)).fetchone()
    return bool(row and row[0] == "1")


def set_light(pid, on, light=None):
    link = link_of(alias_of(pid))
    if light is not None:
        names = [l.get("name") for l in link.snapshot().get("lights") or [] if l.get("name")]
        if light not in names:
            raise ToolError(f"Unknown light '{light}'. Available: {', '.join(names) or 'none'}")
    if not link.command("light", on=on, light=light):
        raise ToolError("Comando luce non partito")


def tool_set_light(args):
    on = args.get("on")
    if type(on) is not bool:
        raise ToolError("on deve essere true o false")
    light = args.get("light")
    if light is not None and not isinstance(light, str):
        raise ToolError("light deve essere una stringa")
    set_light(printer_id(args), on, light)
    return as_text({"printer": args["printer"], "light": light or "all", "on": on})


NOTICE_SEVERITIES = (3, 4)  # HMS "common" / "info": a notice (e.g. SD card full), never a fault that blocks the printer


def hms_handling(item):
    if (item.get("module"), item.get("code")) in HANDS_ON_HMS:
        return "persona"
    return "notifica" if item.get("severity") in NOTICE_SEVERITIES else "sicurezza"


ERROR_CODE_WRITES = {}


def record_error_codes(raw, printer):
    """Keep every fault code seen, so one that has no text yet can be described later."""
    # ponytail: in-memory throttle, a restart may rewrite each code once more.
    try:
        if DB is None:
            return
        now = time.time()
        with DB:
            for item in raw.get("hms_errors") or []:
                code = item.get("full_code")
                key = (printer, code)
                if not code or now - ERROR_CODE_WRITES.get(key, 0) < 60:
                    continue
                ERROR_CODE_WRITES[key] = now
                DB.execute(
                    "INSERT INTO error_codes (printer, code, description, first_seen, last_seen, count) "
                    "VALUES (?, ?, ?, ?, ?, 1) ON CONFLICT(printer, code) DO UPDATE SET "
                    "last_seen=excluded.last_seen, count=count+1, description=excluded.description",
                    (printer, code, item.get("description"), now, now))
    except Exception:  # Bookkeeping must never break a status read.
        pass


def fault_actions(raw, printer=None):
    """Tools that can answer a paused fault remotely: resume/stop, plus ignore for a Bambu popup."""
    if raw.get("state") != "PAUSE":
        return []
    return ["resume", "stop"] + (["ignore"] if as_int(raw.get("print_error")) and is_bambu(printer) else [])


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


def attention(raw, printer=None):
    actions = fault_actions(raw, printer)
    found = [{"handling": hms_handling(e), "description": e.get("description"), "actions": actions,
              "code": e.get("full_code"), "answers": answers_for(e)}
             for e in raw.get("hms_errors") or []]
    record_error_codes(raw, printer or "")
    # A Klipper error seen while idle (e.g. a probe miss during homing): shown and notified, not an active HMS fault.
    return found + ([{"handling": "sicurezza", "description": raw["idle_error"]}] if raw.get("idle_error") else [])


def tool_status(args):
    return as_text(status_dict(args))


def pygmy_lists(alias):
    """Queue, Ready to print and waiting requests for the status, from the local DB only (no printer round-trip, no pruning)."""
    queue = [n for fid, n in DB.execute("SELECT q.file_id, u.name FROM queue q JOIN uploads u ON u.file_id=q.file_id "
                                        "WHERE q.printer=? ORDER BY q.id", (alias,)) if library.exists(fid)]
    ready = [n for fid, n in DB.execute("SELECT file_id, name FROM uploads ORDER BY file_id DESC") if library.exists(fid)]
    pending = DB.execute("SELECT COUNT(*) FROM print_requests WHERE printer=? AND status='pending'", (alias,)).fetchone()[0]
    return {"queue_files": queue, "ready_files": ready, "requests_pending": pending}


def ha_status(alias):
    """The status for Home Assistant: the app/MCP status plus the queue, Ready to print and request lists."""
    result = status_dict({"printer": alias})
    if DB is not None:
        result.update(pygmy_lists(alias))
    return result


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


CHAMBER_PLACEHOLDERS = (0, 5)  # what sensorless Bambu printers put in chamber_temper (A1/P1: a constant 5)
CHAMBER_SEEN = set()  # aliases of unlisted models that once sent a real chamber reading


def chamber_reading(alias, raw, code, klipper):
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
    if known is None and alias not in CHAMBER_SEEN:
        if value in CHAMBER_PLACEHOLDERS:
            return None
        CHAMBER_SEEN.add(alias)
    return value


def status_dict(args):
    raw = status_of(args)
    result = {key: raw.get(key) for key in STATUS_FIELDS}
    result["printer"] = args["printer"]
    result["filament_change"] = filament_change(raw)
    result["hms_count"] = len(raw.get("hms_errors") or [])
    result["attention"] = attention(raw, args["printer"])
    if DB is not None:
        result["awaiting_plate_clear"] = plate_clear_pending(args["printer"])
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
    name_slots(args["printer"], (result.get("ams") or []) + [sl for u in units or [] for sl in u.get("slots") or []])
    result["spaghetti_engine"] = SPAGHETTI_RUNNING
    result["options"] = {**(result.get("options") or {}), "pygmy_spaghetti": spaghetti_watch_on(args["printer"]),
                         "pygmy_spaghetti_pause": spaghetti_pause_on(args["printer"]),
                         "pygmy_start_photo": start_photo_on(args["printer"])}
    if flow_cali_shown(args["printer"], raw):
        result["options"]["pygmy_flow_cali"] = flow_cali(args["printer"])
    for key, val in raw.items():  # Klipper runout sensors: a switch in Options, filament in or out beside it
        kind, _, name = key.partition(" ")
        if kind in ("filament_switch_sensor", "filament_motion_sensor") and isinstance(val, dict) and "enabled" in val:
            result["options"][f"filament_sensor:{name}"] = bool(val["enabled"])
            result.setdefault("filament_sensors", {})[name] = bool(val.get("filament_detected"))
    code = model_code(args["printer"])
    chamber = chamber_reading(args["printer"], raw, code, isinstance(LINKS.get(args["printer"]), MoonrakerLink))
    if chamber is not None:
        result["chamber_temp"] = chamber
    if isinstance(raw.get("chamber_heater"), dict):  # Klipper heater_generic found by name: target, power, range
        result["chamber_heater"] = raw["chamber_heater"]
    if onboard.chamber_sensor(code):  # the door bit is read only on the models it was checked on
        result["door"] = "ON" if raw.get("door_open") else "OFF"
    if DB is not None:
        result["accessories"], result["room"] = accessories_status(args["printer"], raw)
    result["dry_presets"] = [{"label": n, "temp": t, "hours": h, "rh": rh} for n, t, h, rh in DRY_PROFILES]
    if units:
        ams_suggestions(units, result.get("accessories") or [])
    result["motion_style"] = "jog" if envelope_name_of(args["printer"]) == "KLIPPER" else "absolute"
    try:  # a Klipper printer that has not answered toolhead yet has no limits: greys Motion, no error
        result["motion"] = envelope_of(args["printer"]) or False  # the app's limits; False greys Motion
    except ToolError:
        result["motion"] = False
    watch = WATCHES.get(args["printer"])
    if watch:
        result["spaghetti"] = {"verdict": watch.verdict, "score": watch.score, "error": watch.error,
                               "paused": getattr(watch, "paused", None) is True}
    # ponytail: no link (tests, printer not configured) shows "not homed"
    try:
        axes = axes_of(args["printer"], raw)
        result["axes"] = {"homed": axes["homed"], "pos": axes["pos"]}
        live = raw.get("axes") or {}  # Klipper: per-axis homing and a real position, even when only one axis is homed
        if live:
            result["axes"]["homed_axes"] = live.get("homed") or ""
            if len(live.get("pos") or []) >= 3:
                result["axes"]["pos"] = {axis: round(live["pos"][i], 2) for i, axis in enumerate("xyz")}
    except Exception:
        result["axes"] = {"homed": False, "pos": dict.fromkeys("xyz")}
    return result


LIGHT_LOCK = threading.Lock()
LIGHT_POLLS = 8  # Seconds to wait: the real A1 reports the new light state after about 4 s.
LIGHT_SETTLE = 2  # Seconds with the light on before the photo.


def with_light(pid, action):
    """Run action with the chamber light on, then restore it. Returns (result, lit).

    lit is False only when switching on could not be confirmed. The light is never touched during a print.
    """
    with LIGHT_LOCK:
        raw = read_status(alias_of(pid))
        if raw.get("chamber_light") is True:
            return action(), True
        # chamber_light None = no lights_report in the last push: treat as off (the user, dark photo on Alpha)
        if not CFG.get("control") or raw.get("state") not in ACTIONS["start"]["from"]:
            why = "control off" if not CFG.get("control") else f"state {raw.get('state')}"
            print(f"luce per la foto non accesa: {why}", file=sys.stderr, flush=True)
            return action(), None
        try:
            lit = False
            try:
                set_light(pid, True)
                for _ in range(LIGHT_POLLS):
                    time.sleep(1)
                    lit = read_status(alias_of(pid)).get("chamber_light") is True
                    if lit:
                        time.sleep(LIGHT_SETTLE)  # the user: the camera needs a moment to show the lit plate
                        break
            except ToolError:
                pass
            return action(), lit
        finally:
            try:
                set_light(pid, False)
            except ToolError:
                print("luce non ripristinata", file=sys.stderr, flush=True)


FEEDS = {}
FEEDS_LOCK = threading.Lock()


def model_code(alias):
    """Model code of an app-added printer; "" when the store is not there (tests, nothing app-added)."""
    try:
        return (onboard.load_store(store_path()).get(alias) or {}).get("model", "")
    except KeyError:  # no STATE_DIRECTORY
        return ""


def tested_model(alias):
    """Whether the user tested this model by hand: Expert mode stays locked on anything else."""
    code = model_code(alias)
    # Klipper refuses unhomed and out-of-range moves itself, from printer.cfg: nothing to map by hand.
    if code in onboard.TESTED_MODELS or envelope_name_of(alias) == "KLIPPER":
        return True
    # PYGMY_EXPERT_MODELS lets a tester unlock Expert mode on a model whose safe area is being mapped.
    expert = os.environ.get("PYGMY_EXPERT_MODELS") or ""
    return code in {entry.strip() for entry in expert.split(",") if entry.strip()}


def feed_of(alias):
    """One camera reader per printer, shared by the app, the photos and the agent."""
    with FEEDS_LOCK:
        if alias not in FEEDS:
            if isinstance(LINKS.get(alias), MoonrakerLink):  # Klipper: the webcam Moonraker knows about
                link = LINKS[alias]
                FEEDS[alias] = camera.SnapshotFeed(link.snapshot_url, lambda link=link: camera.exif_orientation(*link.cam_flip))
            elif onboard.camera_kind(model_code(alias)) == "rtsp":
                FEEDS[alias] = camera.Go2rtcFeed(alias)  # no JPEG feed on this firmware: ask go2rtc
            else:
                link = link_of(alias)
                pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-cam", der)  # noqa: E731
                FEEDS[alias] = camera.CameraFeed(link.host, link.access_code, check_cert=pin)
        return FEEDS[alias]


def capture_jpeg(pid):
    try:
        return feed_of(alias_of(pid)).latest()
    except camera.CameraError as err:
        raise ToolError(f"Camera: {err}") from None


def snapshot_jpeg(pid):
    return with_light(pid, lambda: capture_jpeg(pid))[0]


def image_content(jpeg):
    return {"type": "image", "data": base64.b64encode(jpeg).decode(), "mimeType": "image/jpeg"}


def tool_camera_snapshot(args):
    pid = printer_id(args)
    jpeg, lit = with_light(pid, lambda: capture_jpeg(pid))
    return [image_content(jpeg)] + (as_text({"avviso": "luce non confermata: la foto puo' essere scura"}) if lit is False else [])


# What the agent must know to judge the plate from the photo, per model (the camera sees each one differently).
PLATE_COMMON = ("I piatti hanno colori diversi e la superficie puo' avere segni lasciati dalle stampe precedenti: "
                "non sono oggetti, non giudicare dal colore. Se una parte del piatto non si vede o hai un dubbio, la risposta "
                "e' unknown: mostra foto e photo_url all'utente e chiedi a lui.")
PLATE_RULES = {
    "A1": "Decidi dalla foto: clear, occupied o unknown. La A1 e' una bed slinger: il piatto puo' stare in qualsiasi "
          "posizione Y e la scocca scoperta sotto non e' un oggetto. " + PLATE_COMMON,
    # Alpha, 2026-11-12: camera high on the front-left, the whole plate in frame at every Z.
    "P1": "Decidi dalla foto: clear, occupied o unknown. La P1S/P1P e' una CoreXY chiusa: il piatto si muove solo in Z "
          "ed e' sempre tutto inquadrato; la testa e i suoi cavi in alto, il cestello di spurgo dietro e le pareti non sono "
          "oggetti. Se la testa copre una parte del piatto, quella parte non si vede: unknown. " + PLATE_COMMON,
}


def plate_rules(pid):
    """pid is CFG's printer id (what the camera calls take), not the alias: find the alias for its model."""
    alias = next((a for a, p in CFG["printers"].items() if p == pid), pid)
    return PLATE_RULES["P1"] if envelope_of(alias) is ENVELOPES["P1"] else PLATE_RULES["A1"]


# Set per request: the phone app sends X-Pygmy-App: 1. Its user watches the live camera, so axes prepares skip
# the plate photo there; agent clients (Claude CLI) do not send the header and keep it.
APP_CALL = threading.local()
# Host header of the request being served, so camera_urls can build a URL without extra config.
REQUEST = threading.local()


def request_host():
    """The Host header without its port, or None outside a request."""
    host = getattr(REQUEST, "host", "")
    return host.split(":")[0] or None


def shot_parts(pid):
    if getattr(APP_CALL, "on", False):
        return [], {}
    jpeg, photo = plate_shot(pid)
    return [image_content(jpeg)], photo


def plate_shot(pid):
    """Plate photo with its url and rules, as plate_photo returns it."""
    jpeg, lit = with_light(pid, lambda: capture_jpeg(pid))
    reply = {"photo_url": store_photo(jpeg), "regole": plate_rules(pid)}
    if lit is False:
        reply["avviso"] = "luce non confermata: la foto puo' essere scura, in dubbio la risposta e' unknown"
    return jpeg, reply


def tool_plate_photo(args):
    jpeg, reply = plate_shot(printer_id(args))
    return [image_content(jpeg)] + as_text(reply)


def tool_hms_diagnose(args):
    raw = status_of(args)
    errors = [
        {
            "code": item.get("code"),
            "module": item.get("module"),
            "severity": SEVERITY.get(item.get("severity"), "sconosciuta"),
            "actions": item.get("actions") or fault_actions(raw, args["printer"]),
            "description": item.get("description"),
            "handling": hms_handling(item),
            "needs_person": hms_handling(item) == "persona",
        }
        for item in raw.get("hms_errors") or []
    ]
    return as_text({"printer": args["printer"], "connected": raw.get("connected"), "errors": errors})


def tool_error_log(_args):
    if DB is None:
        return as_text([])
    keys = ("printer", "code", "description", "first_seen", "last_seen", "count")
    rows = DB.execute(f"SELECT {', '.join(keys)} FROM error_codes "
                      "ORDER BY last_seen DESC LIMIT 50").fetchall()
    return as_text([dict(zip(keys, row)) for row in rows])


class LockedDB:
    """A sqlite3.Connection safe to share across HTTP threads: one global lock."""

    # ponytail: one global lock, per-thread connections if contention ever matters.
    class Rows(list):
        def __init__(self, rows, lastrowid, rowcount):
            super().__init__(rows)
            self.lastrowid = lastrowid
            self.rowcount = rowcount

        def fetchone(self):
            return self[0] if self else None

        def fetchall(self):
            return list(self)

    def __init__(self, conn):
        self.conn = conn
        self._lock = threading.RLock()

    def execute(self, *a):
        with self._lock:
            cur = self.conn.execute(*a)
            return self.Rows(cur.fetchall(), cur.lastrowid, cur.rowcount)

    def commit(self):
        with self._lock:
            self.conn.commit()

    def __enter__(self):
        self._lock.acquire()
        return self.conn.__enter__()

    def __exit__(self, *e):
        try:
            return self.conn.__exit__(*e)
        finally:
            self._lock.release()

    def __getattr__(self, name):
        return getattr(self.conn, name)


def open_db(path):
    global DB
    DB = LockedDB(sqlite3.connect(path, check_same_thread=False))
    DB.executescript(SCHEMA)
    # Databases made by older versions lack these columns; on newer ones ALTER fails and is skipped.
    for sql in ("ALTER TABLE prints ADD COLUMN closed INTEGER DEFAULT 0",
                "ALTER TABLE uploads ADD COLUMN plate TEXT",
                "ALTER TABLE uploads ADD COLUMN feed TEXT",
                "ALTER TABLE print_requests ADD COLUMN status TEXT DEFAULT 'pending'",
                "ALTER TABLE print_requests ADD COLUMN file_id INTEGER",
                "ALTER TABLE print_requests ADD COLUMN note TEXT",
                "ALTER TABLE print_requests ADD COLUMN plates TEXT",
                "ALTER TABLE print_requests ADD COLUMN next_plate INTEGER DEFAULT 0",
                "ALTER TABLE print_requests ADD COLUMN source TEXT DEFAULT 'link'",
                "ALTER TABLE print_requests ADD COLUMN file_name TEXT",
                "ALTER TABLE print_requests ADD COLUMN file_size INTEGER",
                "ALTER TABLE print_requests ADD COLUMN reply TEXT",
                "ALTER TABLE print_requests ADD COLUMN copies INTEGER DEFAULT 1",
                "ALTER TABLE print_requests ADD COLUMN engine TEXT DEFAULT 'orca'",
                "ALTER TABLE print_requests ADD COLUMN choices TEXT",
                "ALTER TABLE print_requests ADD COLUMN slot TEXT",
                "ALTER TABLE print_requests ADD COLUMN facts TEXT",
                "ALTER TABLE print_requests ADD COLUMN stage TEXT",
                "ALTER TABLE print_requests ADD COLUMN slots TEXT"):
        try:
            DB.execute(sql)
        except sqlite3.OperationalError:
            pass
    DB.execute("UPDATE print_requests SET status='done' WHERE done=1 AND status='pending'")
    DB.commit()


def migrate_blobs():
    """Move old `files` BLOBs to the folder, drop uploads rows left without a file."""
    if DB is None:
        return
    with DB:
        for file_id, data in DB.execute("SELECT file_id, data FROM files").fetchall():
            library.save(file_id, data)
        DB.execute("DELETE FROM files")
        for (file_id,) in DB.execute("SELECT file_id FROM uploads").fetchall():
            if not library.exists(file_id):
                DB.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))


def load_profile(alias):
    try:
        return json.loads((Path(CFG["profiles"]) / f"{alias}.json").read_text())
    except (OSError, ValueError, KeyError):
        pass
    entry = onboard.load_store(store_path()).get(alias) if os.environ.get("STATE_DIRECTORY") else None
    profile = entry and onboard.model_profile(entry.get("model"), entry.get("enclosure"), profile_of(alias))
    if profile and entry.get("limits"):  # Klipper: read from printer.cfg when added
        profile = onboard.apply_cfg_limits(profile, entry["limits"])
    if not profile:
        raise ToolError(f"Profilo di {alias} mancante o non valido: comando rifiutato")
    return profile


def require_support(alias, action):
    if load_profile(alias).get("supports", {}).get(action) is not True:
        raise ToolError(f"This printer's profile does not allow {action}")


def limit_value(limits, name):
    entry = limits.get(name)
    value = entry.get("value") if isinstance(entry, dict) else None
    source = entry.get("source") if isinstance(entry, dict) else None
    if type(value) not in (int, float) or not (isinstance(source, str) and source.strip()):
        raise ToolError(f"Limite {name} senza valore o fonte nel profilo: comando rifiutato")
    return value


def check_temperature(alias, heater, target):
    """Validate against the profile and return the one-step ceiling."""
    if heater == "chamber":
        return check_chamber(alias, target)
    if heater not in ("nozzle", "bed"):
        raise ToolError("heater deve essere nozzle o bed")
    if type(target) is not int:
        raise ToolError("target deve essere un intero in gradi Celsius")
    limits = load_profile(alias).get("limits", {})
    maximum = limit_value(limits, f"{heater}_max_c")
    ceiling = limit_value(limits, f"{heater}_confirm_above_c")
    if not 0 <= target <= maximum:
        raise ToolError(f"Temperatura fuori limite: massimo {maximum} gradi per {heater}")
    return ceiling


def check_chamber(alias, target):
    """A chamber target: only for a heater the printer reports (Klipper heater_generic), within its own range.
    Ceiling 0: heating the chamber always asks for a confirmation; 0 turns it off."""
    if type(target) is not int:
        raise ToolError("The chamber target must be a whole number of °C")
    box = read_status(alias).get("chamber_heater")
    if not isinstance(box, dict):
        raise ToolError("This printer reports no chamber heater Pygmy can drive")
    lo, hi = box.get("min"), box.get("max")
    if type(lo) not in (int, float) or type(hi) not in (int, float):
        raise ToolError("The chamber heater's range is not in the printer's config: no target is sent")
    if target != 0 and not lo <= target <= hi:
        raise ToolError(f"Chamber target out of range: the printer's config allows {lo:g} to {hi:g} °C (0 turns it off)")
    return 0


def assert_unlocked(alias, action=None):
    """Pause and stop are safety commands: an unknown last outcome must never refuse them."""
    if action in ("pause", "stop"):
        return
    row = DB.execute("SELECT c.action FROM locks l JOIN commands c ON c.key=l.key WHERE l.printer=?", (alias,)).fetchone()
    if row and row[0] in ("stop", "pause", "resume") and isinstance(link_of(alias), MoonrakerLink):
        # Klipper acts on these only once its start routine is over, so the answer came late: read the state now.
        # A Bambu printer keeps its lock: there an unknown outcome really is unknown, and recheck is the way out.
        try:
            settle_lock(alias)
            return
        except ToolError:
            pass
    if row and row[0] == "start" and not isinstance(link_of(alias), MoonrakerLink):
        # A start the printer never ran leaves it idle: nothing is going to happen, so release instead of
        # leaving "busy" on a printer that is doing nothing. A printer that is preparing or printing keeps the lock.
        try:
            if read_status(alias).get("state") in ("IDLE", "FINISH", "FAILED"):
                settle_lock(alias)
                return
        except ToolError:
            pass
    if row or DB.execute("SELECT 1 FROM locks WHERE printer=?", (alias,)).fetchone():
        raise ToolError(f"The last command on {alias} has an unknown outcome: run recheck before sending another")


def settle_lock(alias):
    """Read the printer again for the command left with an unknown outcome and release the lock. Nothing is resent."""
    lock = DB.execute("SELECT key FROM locks WHERE printer=?", (alias,)).fetchone()
    if lock is None:
        return None
    raw = read_status(alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} ancora disconnessa: blocco mantenuto")
    action, params = DB.execute("SELECT action, params FROM commands WHERE key=?", lock).fetchone()
    params = json.loads(params) if params else {}
    outcome = "confirmed" if observed(action, params, raw) else "not_applied"
    return finish(lock[0], alias, action, params, outcome, f"stato riletto: {raw.get('state')}")


def blocked_reason(action, raw):
    if raw.get("connected") is not True:
        return "The printer is not connected"
    allowed = ACTIONS[action]["from"]
    if allowed and raw.get("state") not in allowed:
        return f"Not possible while the printer is {raw.get('state')}"
    faults = [e for e in raw.get("hms_errors") or [] if e.get("severity") not in NOTICE_SEVERITIES]
    if action == "start" and faults:
        details = "; ".join(str(e.get("description") or e.get("code")) for e in faults)
        return f"The printer reports HMS errors: {details}"
    return None


def observed(action, params, raw):
    if raw.get("connected") is not True:
        return False
    if action == "temperature":
        heater, target = params.get("heater"), params.get("target")
        if heater is None or target is None:
            return False
        value = (raw.get("temperatures") or {}).get(f"{heater}_target")
        return type(value) in (int, float) and abs(value - target) <= 1
    return raw.get("state") in ACTIONS[action]["to"]


def save(key, alias, action, params, outcome, detail):
    DB.execute(
        "INSERT OR REPLACE INTO commands VALUES (?,?,?,?,?,?)",
        (key, alias, action, json.dumps(params, sort_keys=True), outcome, detail),
    )


def finish(key, alias, action, params, outcome, detail):
    with DB:
        save(key, alias, action, params, outcome, detail)
        DB.execute("DELETE FROM locks WHERE printer=?", (alias,))
    return {"printer": alias, "action": action, "outcome": outcome, "detail": detail}


def wait_for_outcome(alias, action, params):
    """Return the last state seen and whether the expected state was observed."""
    profile = load_profile(alias)
    limit = profile.get(f"{action}_timeout_s", profile.get("command_timeout_s", DEFAULT_TIMEOUT_S))
    deadline = time.monotonic() + float(limit)
    started = time.time() - 5  # margin: the reply may be stamped just before the wait starts
    state = None
    while time.monotonic() < deadline:
        try:
            raw = read_status(alias)
        except ToolError:
            time.sleep(POLL_S)
            continue
        state = raw.get("state")
        if observed(action, params, raw):
            return state, True
        if action == "start":
            # A printer that answered "fail" will not start: end now instead of outliving the client timeout.
            try:
                reply = getattr(link_of(alias), "start_reply", None)
            except ToolError:
                reply = None
            if isinstance(reply, dict) and reply.get("at", 0) >= started and reply.get("result") == "fail":
                return state, False
        time.sleep(POLL_S)
    return state, False


def start_not_seen_note(alias, params):
    """Say what the printer did with a start it never ran, instead of a bare "outcome unknown"."""
    try:
        raw = read_status(alias)
        sent = (params.get("reprint") or {}).get("name") or load_upload(params.get("file_id"))["name"] if isinstance(params, dict) else None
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
        reply = getattr(link_of(alias), "start_reply", None)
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


def consume_token(token, alias, action):
    if not isinstance(token, str):
        raise ToolError("Token di conferma mancante")
    digest = hashlib.sha256(token.encode()).hexdigest()
    with DB:
        row = DB.execute(
            "SELECT params FROM tokens WHERE hash=? AND printer=? AND action=? AND expires>?",
            (digest, alias, action, time.time()),
        ).fetchone()
        if row:
            DB.execute("DELETE FROM tokens WHERE hash=?", (digest,))
    if row is None:
        raise ToolError("Token di conferma non valido, scaduto o per un altro comando")
    return json.loads(row[0])


def peek_token(token, alias, action):
    """The params a valid token carries, without using it; None when it is not valid."""
    if not isinstance(token, str):
        return None
    row = DB.execute("SELECT params FROM tokens WHERE hash=? AND printer=? AND action=? AND expires>?",
                     (hashlib.sha256(token.encode()).hexdigest(), alias, action, time.time())).fetchone()
    return json.loads(row[0]) if row else None


def replay_of(key, alias, action, params):
    row = DB.execute("SELECT printer, action, params, outcome, detail FROM commands WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    same_params = params is None or row[2] == json.dumps(params, sort_keys=True)
    if (row[0], row[1]) != (alias, action) or not same_params:
        raise ToolError("idempotency_key gia' usata per un comando diverso")
    return {"printer": alias, "action": action, "outcome": row[3], "detail": row[4], "replayed": True}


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


def send_reprint(alias, job, raw, slots=None):
    """Start a file already on the printer: no upload. A not-sent start is not retried: the lock stays and recheck decides."""
    link = link_of(alias)
    if isinstance(link, MoonrakerLink):
        if not link.start_print(job["path"]):
            raise ToolError("Comando non partito")
        return
    filaments = job["filaments"]
    feed = None  # None: the external spool, like the library path
    try:
        if slots is not None:  # the spools the user picked on the sheet
            feed = slots_feed(slots, token_filaments({"reprint": job}), raw)
        elif onboard.ams_trays(raw.get("ams")):
            if len(filaments) >= 2:
                feed = multi_feed_tuple(filaments, raw)
            else:
                color = next((m[0] for f in filaments if (m := re.match(r"#[0-9A-Fa-f]{6}", f["color"]))), None)
                feed = (feed_for({"filament": job["filament"]}, raw, color)[0],)
    except ValueError as err:
        raise ftps.UploadError(str(err)) from None  # nothing sent yet
    mode = flow_cali(alias) if supports_flow_cali(getattr(link, "snapshot", dict)() or {}) else "auto"
    kw = {"flow_cali": mode} if "flow_cali" in inspect.signature(link.start_print).parameters else {}
    if not link.start_print(job["path"], feed or (254,), job["plate"], **kw):
        raise ToolError("Comando non partito")


def send_command(key, alias, action, params, raw):
    if action != "start":
        # Not sent means not retried: the lock stays and recheck decides.
        if not link_of(alias).command(action, **(params or {})):
            raise ToolError("Comando non partito")
        return
    if params.get("reprint"):
        return send_reprint(alias, params["reprint"], raw, params.get("slots"))
    row = DB.execute("SELECT u.name FROM uploads u WHERE file_id=?", (params["file_id"],)).fetchone()
    if row is None:
        raise ftps.UploadError("file non più presente in Pygmy: ricaricalo")
    try:
        data = library.read(params["file_id"])
    except FileNotFoundError:
        raise ftps.UploadError("file non più presente in Pygmy: ricaricalo") from None
    link = link_of(alias)
    if isinstance(link, MoonrakerLink):  # Klipper: plain G-code over HTTP, no AMS, no FTPS
        return start_klipper(link, row[0], data)
    feed = None  # None: the external spool, the A1's path unchanged
    overridden = params.get("slots") is not None  # the spools the user picked on the sheet win over Print now's
    filaments = upload_filaments(params["file_id"])
    multi = not overridden and len(filaments) >= 2 and bool(onboard.ams_trays(raw.get("ams")))
    try:
        picked = None if overridden or multi else chosen_feed(params["file_id"], raw)
        if overridden:
            feed = slots_feed(params["slots"], token_filaments(params), raw)
    except ValueError as err:
        raise ftps.UploadError(str(err)) from None  # nothing sent yet
    if overridden:
        pass  # feed is the user's choice
    elif multi:
        try:  # the sheet's mapping: a saved pick that is external or stale falls back to the AMS
            feed = multi_feed_tuple(filaments, raw, stored_feed(params["file_id"]))
        except ValueError as err:
            raise ftps.UploadError(str(err)) from None  # nothing sent yet
    elif picked is not None:
        feed = picked if any(i != 254 for i in picked) else None  # all external: the plain path
    elif onboard.ams_trays(raw.get("ams")):
        try:
            feed = (feed_for(load_upload(params["file_id"]), raw, upload_color(params["file_id"]))[0],)
        except ValueError as err:
            raise ftps.UploadError(str(err)) from None  # nothing sent yet
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    ftps.upload(link.host, link.access_code, row[0], data, check_cert=pin)
    # Not sent means not retried: the lock stays and recheck decides.
    plate = sliced_plate(data)
    mode = flow_cali(alias) if supports_flow_cali(getattr(link, "snapshot", dict)() or {}) else "auto"
    # Only links that know the setting get it (Moonraker's start_print has no such argument).
    kw = {"flow_cali": mode} if "flow_cali" in inspect.signature(link.start_print).parameters else {}
    started = (link.start_print(row[0], feed or (254,), plate, **kw) if plate != 1
               else link.start_print(row[0], feed, **kw) if feed
               else link.start_print(row[0], **kw))
    if not started:
        raise ToolError("Comando non partito")


def execute(alias, action, params, key, token=None, extra=None):
    """Send at most one command for this key. `params` is None when the token carries it; `extra` is added to them."""
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with COMMAND_LOCK:
        previous = replay_of(key, alias, action, params)
        if previous:
            return previous
        assert_unlocked(alias, action)
        if token is not None:
            params = consume_token(token, alias, action)
            if extra:
                params = {**params, **extra}
        elif params is None and action in ("start", "stop", "temperature"):
            raise ToolError("token mancante o scaduto: rifai prepare_...")
        raw = read_status(alias)
        if action == "resume" and raw.get("resume_blocked"):
            raise ToolError("Pause expired: Klipper turned off the motors and heaters, this print can't be resumed. Cancel it.")
        if action == "ignore" and (isinstance(link_of(alias), MoonrakerLink)
                                   or raw.get("state") != "PAUSE" or not as_int(raw.get("print_error"))):
            raise ToolError("Nothing to ignore: the printer is not paused on an error")
        reason = blocked_reason(action, raw)
        if reason:
            with DB:
                save(key, alias, action, params, "rejected", reason)
            return {"printer": alias, "action": action, "outcome": "rejected", "detail": reason}
        # Locked before sending: a crash after the POST must not leave the printer free for new commands.
        with DB:
            save(key, alias, action, params, "unknown", UNKNOWN)
            DB.execute("INSERT OR REPLACE INTO locks VALUES (?,?)", (alias, key))
        try:
            send_command(key, alias, action, params, raw)
        except ftps.UploadError as err:
            # Nothing was started: the upload failed before project_file.
            return finish(key, alias, action, params, "rejected", str(err))
        except ToolError:
            return {"printer": alias, "action": action, "outcome": "unknown", "detail": UNKNOWN}
        state, seen = wait_for_outcome(alias, action, params)
        fid = params.get("file_id") if action == "start" and isinstance(params, dict) else None
        if action == "start":  # sent: remembered even when the printer has not confirmed it yet
            row = DB.execute("SELECT name FROM uploads WHERE file_id=?", (fid,)).fetchone() if fid is not None else None
            reprint = params.get("reprint") if isinstance(params, dict) else None
            record_print(alias, reprint["name"] if reprint else row[0] if row else (str(fid) if fid is not None else ""), fid)
            if reprint:
                invalidate_printer_files(alias)
        if seen:
            if fid is not None:
                pop_queued(alias, fid)
            return finish(key, alias, action, params, "confirmed", f"osservato stato {state}")
        note = start_not_seen_note(alias, params) if action == "start" else ""
        return {"printer": alias, "action": action, "outcome": "unknown", "detail": f"{note}; {UNKNOWN}" if note else UNKNOWN}


def command_reply(result):
    if result["outcome"] != "confirmed":
        raise ToolError(f"{result['action']} su {result['printer']}: {result['outcome']}, {result['detail']}")
    return as_text(result)


def issue_token(alias, action, params, summary, **extra):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with DB:
        DB.execute("DELETE FROM tokens WHERE expires<=?", (now,))
        DB.execute(
            "INSERT INTO tokens VALUES (?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), alias, action, json.dumps(params, sort_keys=True), now + TOKEN_TTL_S),
        )
    return as_text({"printer": alias, "summary": summary, "confirm_token": token, "expires_in_s": TOKEN_TTL_S, **extra})


def simple_command(action):
    def run(args):
        printer_id(args)
        require_support(args["printer"], action)
        return command_reply(execute(args["printer"], action, {}, args.get("idempotency_key")))
    return run


def tool_ignore(args):
    """Bambu only, checked in execute: no profile can enable it on Klipper."""
    printer_id(args)
    return command_reply(execute(args["printer"], "ignore", {}, args.get("idempotency_key")))


def tool_prepare_stop(args):
    printer_id(args)
    alias = args["printer"]
    require_support(alias, "stop")
    with COMMAND_LOCK:
        assert_unlocked(alias, "stop")
        raw = read_status(alias)
        reason = blocked_reason("stop", raw)
        if reason:
            raise ToolError(f"stop su {alias}: {reason}")
        summary = f"Stop della stampa '{raw.get('subtask_name')}' su {alias}, al {raw.get('progress')}%. Irreversibile."
        return issue_token(alias, "stop", {}, summary)


def tool_confirm_stop(args):
    printer_id(args)
    AXES.pop(args["printer"], None)
    require_support(args["printer"], "stop")
    return command_reply(execute(args["printer"], "stop", None, args.get("idempotency_key"), token=args.get("token")))


def tool_set_temperature(args):
    printer_id(args)
    alias, heater, target = args["printer"], args.get("heater"), args.get("target")
    if target > check_temperature(alias, heater, target):
        raise ToolError("Sopra la soglia del profilo: usa prepare_temperature e chiedi conferma all'utente")
    params = {"heater": heater, "target": target}
    return command_reply(execute(alias, "temperature", params, args.get("idempotency_key")))


def tool_prepare_temperature(args):
    printer_id(args)
    alias, heater, target = args["printer"], args.get("heater"), args.get("target")
    check_temperature(alias, heater, target)
    with COMMAND_LOCK:
        assert_unlocked(alias)
        reason = blocked_reason("temperature", read_status(alias))
        if reason:
            raise ToolError(f"temperatura su {alias}: {reason}")
        return issue_token(alias, "temperature", {"heater": heater, "target": target}, f"{heater} di {alias} a {target} gradi.")


def tool_confirm_temperature(args):
    printer_id(args)
    return command_reply(execute(args["printer"], "temperature", None, args.get("idempotency_key"), token=args.get("token")))


def metadata(archive, name):
    if archive.getinfo(name).file_size > MAX_METADATA:
        raise ToolError("3MF con metadati troppo grandi")
    return archive.read(name)


def weight_from_length(info, settings, filament):
    """Grams from filament length, for slicers that leave the weight empty. None when it cannot be worked out."""
    match = re.search(r'<filament\b[^>]*\sid="(\d+)"[^>]*\sused_m="([\d.]+)"', info)
    try:
        index = int(match[1]) - 1
        density = float(settings["filament_density"][index]) or TYPICAL_DENSITY[filament]
        radius = float(settings["filament_diameter"][index]) / 2
        return round(float(match[2]) * math.pi * radius ** 2 * density, 2)
    except (TypeError, KeyError, IndexError, ValueError):
        return None


def inspect_3mf(data):
    """Facts about what the file was sliced for. Orca leaves printer_model_id empty, project settings are reliable."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            plates = [n for n in archive.namelist() if re.fullmatch(r"Metadata/plate_\d+\.gcode", n)]
            settings = json.loads(metadata(archive, "Metadata/project_settings.config"))
            info = metadata(archive, "Metadata/slice_info.config").decode()
        model, nozzle = settings["printer_model"], settings["nozzle_diameter"][0]
    except (zipfile.BadZipFile, zlib.error, KeyError, IndexError, TypeError, ValueError, OSError, NotImplementedError, RuntimeError):
        raise ToolError("Not a valid file: a sliced 3MF is needed") from None
    if len(plates) != 1:  # one sliced plate, any number: a picked plate of a project keeps its own (2026-11-15)
        raise ToolError("A sliced 3MF with a single plate is needed")
    filaments = sorted(set(re.findall(r'<filament\b[^>]*\stype="([^"]+)"', info)))
    if not filaments:
        raise ToolError("Not a valid file: a sliced 3MF is needed")
    prediction = re.search(r'key="prediction" value="(\d+)"', info)
    weight = re.search(r'key="weight" value="([\d.]+)"', info)
    if not (isinstance(model, str) and isinstance(nozzle, str) and prediction):
        raise ToolError("Not a valid file: a sliced 3MF is needed")
    # Only for the summary and the spool warning, and Orca 2.4.2 leaves it empty.
    weight_g = float(weight[1]) if weight else weight_from_length(info, settings, filaments[0])
    plate = settings.get("curr_bed_type")
    return {"model": model, "nozzle": nozzle, "filament": "/".join(filaments), "time_s": int(prediction[1]), "weight_g": weight_g,
            "plate": plate if isinstance(plate, str) and plate else None}


def sliced_plate(data):
    """Number of the one sliced plate in a .gcode.3mf (1 when unreadable: upload_file already checked it)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for n in archive.namelist():
                if m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n):
                    return int(m[1])
    except (zipfile.BadZipFile, OSError):
        pass
    return 1


def plate_png(data, path, any_plate=False):
    """Base64 PNG of the plate at `path` in a 3MF (or, with any_plate, its first plate image); None when there is none."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = archive.namelist()
            name = path if path in names or not any_plate else next((n for n in names if re.fullmatch(r"Metadata/plate_\d+\.png", n)), None)
            png = archive.read(name) if name in names else None
            if png is None and any_plate:  # sliced here, so no image from Orca: draw it
                num = next((m.group(1) for n in names if (m := re.fullmatch(r"Metadata/plate_(\d+)\.gcode", n))), None)
                images = preview.plate_images(data, num) if num else {}
                png = images[max(images)] if images else None
    except (KeyError, zipfile.BadZipFile, zlib.error, OSError, NotImplementedError, RuntimeError):
        return None
    return base64.b64encode(png).decode() if png is not None and len(png) < 2_000_000 else None


def tool_plate_preview(args):
    """Thumbnail of one plate of a draft project, for the plate picker."""
    rid, n = args.get("id"), args.get("plate")
    if type(rid) is not int or type(n) is not int:
        raise ToolError("No such plate")
    row = DB.execute("SELECT m.data, r.facts FROM models m JOIN print_requests r ON r.id=m.request_id WHERE m.request_id=?",
                     (rid,)).fetchone()
    if row is None:
        raise ToolError("No such plate")
    info = {p.get("n"): p for p in (json.loads(row[1]) if row[1] else {}).get("plate_info") or []}
    path = (info.get(n) or {}).get("thumb") or f"Metadata/plate_{n}.png"
    return as_text({"png": plate_png(row[0], path)})


def tool_file_preview(args):
    """The sliced plate image inside a stored .gcode.3mf, for the app before printing."""
    file_id = args.get("file_id")
    if type(file_id) is not int:
        raise ToolError("No such file")
    try:
        data = library.read(file_id)
    except OSError:
        raise ToolError("No such file") from None
    return as_text({"png": plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", any_plate=True)})


def _job_stem(name):
    """A job name without the extensions Moonraker and the printer add, case-insensitive."""
    return re.sub(r"\.gcode\.3mf$|\.3mf$|\.gcode$", "", name or "", flags=re.IGNORECASE).lower()


def _job_library_file(alias, job):
    """The stored 3MF of the print running now when Pygmy started it (bytes), else None.

    A print request names its plates; a start straight from prepare/confirm_print_start (app, agent) has only
    its prints row."""
    if not job:
        return None
    candidates = []
    row = DB.execute("SELECT file_id, plates, file_name FROM print_requests "
                     "WHERE printer=? AND status='started' ORDER BY id DESC LIMIT 1", (alias,)).fetchone()
    if row is not None:
        file_id, plates, file_name = row
        candidates += [(fid, file_name) for fid in (json.loads(plates) if plates else ([file_id] if file_id is not None else []))]
    row = DB.execute("SELECT file_id, name FROM prints WHERE printer=? AND closed=0 AND file_id IS NOT NULL "
                     "ORDER BY id DESC LIMIT 1", (alias,)).fetchone()
    if row is not None and str(row[0]).isdigit():
        candidates.append((int(row[0]), row[1]))
    for fid, file_name in candidates:
        up = DB.execute("SELECT name FROM uploads WHERE file_id=?", (fid,)).fetchone()
        if _job_stem(up[0] if up else file_name) != _job_stem(job):
            continue
        try:
            return library.read(fid)
        except OSError:
            continue
    return None


def bambu_preview(alias, job):
    """The plate image Pygmy stored for this job, if Pygmy started the print that is running; else None."""
    data = _job_library_file(alias, job)
    return None if data is None else _thumb_of_3mf(data)


# Which ids the printer takes (proven on a real A1 mini file, skip_cubes.gcode.3mf, 2026-12-15): a Bambu/Orca
# .gcode.3mf numbers each object twice. Metadata/plate_N.json bbox_objects "id" (154/155/156) is the slicer's own
# number and appears nowhere in the G-code. Metadata/slice_info.config <object identify_id> (99/119/139) is the one in
# the G-code: header "; model label id: 99,119,139" and "; start printing object, unique label id: 99" around each
# object's M624/M625 block, and the M624 argument is base64 of a 64-bit mask whose bit k is the k-th id of that header
# list (99 -> AQAA.. = 1, 119 -> 2, 139 -> 4); so the firmware resolves obj_list through those label ids, and a
# plate-json id would match nothing (or another object). Published protocol notes (bambu-printer-manager's MQTT
# reference) also take obj_list from slice_info identify_id, paired to bbox_objects by position in the list.
# Pairing rule, checked on that file and on a real 3-part print (bbox ids 72/73/74, labels 8/12/16): the plate's
# slice_info rows and bbox_objects come in the same order with the same names, and the G-code label list (when read)
# holds the same ids; the G-code extrusions of label 99/119/139 lie inside bbox 154/155/156 respectively.
# Anything that does not line up is refused rather than guessed.
OBJECTS_MISMATCH = "Can't match the objects of this file to the printer's list: skipping could remove the wrong piece"


class ObjectsMismatch(Exception):
    """The plate's bbox_objects and its slice_info identify_ids do not pair up one to one."""


def _bbox_objects(text):
    """Objects of one Metadata/plate_N.json (bytes or str): [{id, label, n, bbox, polygon, skipped, current}], [] when none.

    id here is still the plate-json number; _with_printer_ids swaps in the id the printer uses."""
    try:
        listed = json.loads(text).get("bbox_objects")
    except (ValueError, AttributeError):
        return []
    objects = []
    for o in listed if isinstance(listed, list) else []:
        if not isinstance(o, dict) or type(o.get("id")) is not int:
            continue
        box = o.get("bbox")
        ok = isinstance(box, list) and len(box) == 4 and all(type(v) in (int, float) for v in box)
        n = len(objects) + 1
        name = o.get("name")
        objects.append({"id": str(o["id"]), "name": name if isinstance(name, str) else None,
                        "label": name if isinstance(name, str) and name else f"Object {n}", "n": n,
                        "bbox": list(box) if ok else None, "polygon": None, "skipped": False, "current": False})
    return objects


def _slice_objects(text, plate):
    """[(identify_id, name)] of plate `plate` in Metadata/slice_info.config, in file order; ObjectsMismatch when unreadable."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, TypeError, ValueError) as err:
        raise ObjectsMismatch("slice_info.config unreadable") from err
    found = []
    for p in root.iter("plate"):
        index = [m.get("value") for m in p.findall("metadata") if m.get("key") == "index"]
        if index == [str(plate)]:
            found.append([(o.get("identify_id"), o.get("name")) for o in p.findall("object")])
    if len(found) != 1:
        raise ObjectsMismatch(f"plate {plate} not once in slice_info.config")
    return found[0]


def _gcode_label_ids(head):
    """The ids of the G-code header line "; model label id: 99,119,139" (first 64 KB), or None when there is none."""
    m = re.search(rb"^; model label id: ([0-9,]*)\r?$", head[:65536], re.M)
    return None if m is None else [x.decode() for x in m[1].split(b",") if x]


def _with_printer_ids(objects, slice_text, plate, labels=None):
    """objects (from _bbox_objects) with id = the identify_id the printer uses; ObjectsMismatch unless they pair up.

    Pairs by position; every pair must have the same name, every identify_id be a distinct number, and the G-code
    label list (when given) hold exactly those ids in that order."""
    if not objects:
        return objects
    if slice_text is None:
        raise ObjectsMismatch("no slice_info.config")
    rows = _slice_objects(slice_text, plate)
    if len(rows) != len(objects):
        raise ObjectsMismatch("object counts differ")
    ids = []
    for o, (ident, name) in zip(objects, rows):
        if not (isinstance(ident, str) and re.fullmatch(r"[0-9]{1,9}", ident)) or name != o["name"]:
            raise ObjectsMismatch("objects do not pair up")
        ids.append(str(int(ident)))
    if len(set(ids)) != len(ids) or (labels is not None and labels != ids):
        raise ObjectsMismatch("ids do not agree")
    return [{k: v for k, v in o.items() if k != "name"} | {"id": i} for o, i in zip(objects, ids)]


def objects_of_3mf(data):
    """(objects, png) of the sliced plate of a .gcode.3mf: bbox_objects of its plate_N.json with the printer's ids from
    slice_info.config (and the G-code labels), and the plate picture. ObjectsMismatch when those do not pair up."""
    objects = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            plate = sliced_plate(data)
            objects = _bbox_objects(archive.read(f"Metadata/plate_{plate}.json"))
            names = archive.namelist()
            info = archive.read("Metadata/slice_info.config") if "Metadata/slice_info.config" in names else None
            labels = None
            if f"Metadata/plate_{plate}.gcode" in names:
                with archive.open(f"Metadata/plate_{plate}.gcode") as g:
                    labels = _gcode_label_ids(g.read(65536))
            objects = _with_printer_ids(objects, info, plate, labels)
    except (KeyError, zipfile.BadZipFile, zlib.error, OSError, NotImplementedError, RuntimeError):
        objects = []
    return objects, _thumb_of_3mf(data)


def _objects_from_printer(link, path, pin):
    """(objects, png) of a printer file: its plate_N.json files and pictures, and Metadata/slice_info.config.

    slice_info.config comes after the plate G-code in the files OrcaSlicer writes, so the read goes through the G-code
    (not kept) and stops once slice_info.config is in; a file laid out otherwise is read whole."""
    gcode = re.compile(r"Metadata/plate_(\d+)\.gcode")
    walk = ftps.ZipWalk(keep=lambda n: re.fullmatch(r"Metadata/plate_\d+\.(json|png)|Metadata/slice_info\.config", n)
                        is not None, stop_at=lambda n: False)

    def enough(block):
        walk.feed(block)
        return "Metadata/slice_info.config" in walk.kept

    data, stopped = ftps.read_until(link.host, link.access_code, path, enough, check_cert=pin)
    plates = [int(m[1]) for n in walk.names if (m := gcode.fullmatch(n))]
    if not stopped or len(plates) != 1:
        if not zipfile.is_zipfile(io.BytesIO(data)):
            raise UnreadableCopy(path)
        return objects_of_3mf(data)
    num = plates[0]
    text, png = walk.kept.get(f"Metadata/plate_{num}.json"), walk.kept.get(f"Metadata/plate_{num}.png")
    objects = _bbox_objects(text) if text is not None else []
    return (_with_printer_ids(objects, walk.kept["Metadata/slice_info.config"], num),
            base64.b64encode(png).decode() if png is not None and len(png) < 2_000_000 else None)


class UnreadableCopy(Exception):
    """The printer sent bytes that are not a 3MF (a real A1 answers some files with zeros)."""


def _objects_note(objects):
    if not objects:
        return "This file has no object list: turn on Label objects in the slicer, slice again and print that file"
    if len(objects) == 1:
        return "This plate has a single object: nothing to skip, use Stop to end the print"
    return None


def bambu_objects(alias, job):
    """(objects, png, note) of the Bambu job printing now: Pygmy's library copy first, else a partial read of the printer's file.

    Cached per (printer, job); a read that failed is not cached."""
    key = (alias, job)
    if key in OBJECTS_CACHE:
        return OBJECTS_CACHE[key]
    pretty = app_names_models()[0].get(alias, alias)
    try:
        data = _job_library_file(alias, job)
        if data is not None:
            objects, png = objects_of_3mf(data)
        else:
            objects, png = _objects_from_job_file(alias, job, pretty)
    except ftps.NotFoundError:
        return [], None, f"Could not find {job} on {pretty} or in Pygmy's library, so its objects are unknown"
    except UnreadableCopy:
        return [], None, (f"{pretty} sent an unreadable copy of {job}, so its objects are unknown. "
                          "Start it from Pygmy next time and the list comes from Pygmy's copy")
    except ftps.FtpError as err:
        return [], None, f"Could not read {job} from {pretty}: {err}"
    except ToolError as err:
        return [], None, str(err)
    except ObjectsMismatch:
        objects, png = None, None
    result = ([], None, OBJECTS_MISMATCH) if objects is None else (objects, png, _objects_note(objects))
    OBJECTS_CACHE[key] = result
    return result


def _objects_from_job_file(alias, job, pretty):
    """Objects of the job's file on the printer, under its FTPS lock; ftps.NotFoundError when it is nowhere."""
    link = link_of(alias)
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    names = (f"{job}.gcode.3mf", f"{job}.3mf")
    listing, _error, _reading = _printer_files_state(alias)
    if listing is not None:
        paths = [f["path"] for f in listing if f["name"] in names and f.get("path") and f.get("on_printer")]
    else:  # no listing yet: ask the printer for the file itself
        paths = [p for n in names for p in (n, f"cache/{n}")]
    lock = ftps_lock(alias)
    if not lock.acquire(timeout=FTPS_WAIT):
        raise ToolError(f"{pretty} is busy reading its files, try again in a moment")
    try:
        for path in paths:
            try:
                return _objects_from_printer(link, path, pin)
            except ftps.NotFoundError:
                continue
    finally:
        lock.release()
    raise ftps.NotFoundError(job)


def _klipper_objects(status):
    """Unified objects from MoonrakerLink.print_objects()."""
    objects = []
    for o in status["objects"]:
        polygon = [[p[0], p[1]] for p in o.get("polygon") or [] if isinstance(p, list) and len(p) >= 2
                   and all(type(v) in (int, float) for v in p[:2])] or None
        center = o.get("center")
        if polygon:
            xs, ys = [p[0] for p in polygon], [p[1] for p in polygon]
            bbox = [min(xs), min(ys), max(xs), max(ys)]
        elif isinstance(center, list) and len(center) >= 2 and all(type(v) in (int, float) for v in center[:2]):
            bbox = [center[0] - 5, center[1] - 5, center[0] + 5, center[1] + 5]
        else:
            bbox = None
        objects.append({"id": o["name"], "label": o["name"], "n": len(objects) + 1, "bbox": bbox, "polygon": polygon,
                        "skipped": o["name"] in status["excluded_objects"], "current": o["name"] == status["current_object"]})
    return objects


def forget_objects(alias):
    """Drop the object list and the skipped ids of a printer: a new print run starts from zero (a reprint keeps the job name)."""
    for store in (OBJECTS_CACHE, SKIPPED):
        for key in [k for k in list(store) if k[0] == alias]:
            store.pop(key, None)


def read_objects(alias, link, snapshot, pretty, with_image=True):
    """(objects, png, note) of the print running now, skipped flags merged. Never raises."""
    job = snapshot.get("subtask_name")
    klipper = isinstance(link, MoonrakerLink)
    if snapshot.get("state") not in ("RUNNING", "PAUSE") or not (job or klipper):
        return [], None, f"Nothing is printing on {pretty}"
    objects, png, note = [], None, None
    try:
        if klipper:
            status = link.print_objects()
            if status is None:
                note = f"{pretty} has no [exclude_object] section in its Klipper config"
            else:
                objects = _klipper_objects(status)
                note = None if objects else "This file has no object labels: slice it with Label objects on"
                with link.lock:
                    filename = (link.raw.get("print_stats") or {}).get("filename")
                try:
                    thumb = link.thumbnail(filename) if filename and with_image else None
                except Exception:  # noqa: BLE001 - the picture is optional, the list is not
                    thumb = None
                png = base64.b64encode(thumb).decode() if thumb else None
        else:
            objects, png, note = bambu_objects(alias, job)
            gone = set(SKIPPED.get((alias, job), ())) | {str(int(i)) for i in snapshot.get("s_obj") or []
                                                            if type(i) is int or (isinstance(i, str) and re.fullmatch(r"[0-9]{1,9}", i))}
            objects = [{**o, "skipped": o["id"] in gone} for o in objects]
    except (urllib.error.URLError, OSError, ValueError) as err:
        objects, png, note = [], None, f"Could not read the objects from {pretty}: {err}"
    except Exception as err:  # noqa: BLE001 - a list is never worth an error
        traceback.print_exc()
        objects, png, note = [], None, f"Could not read the objects from {pretty} ({type(err).__name__})"
    return objects, png, note


# Plate coordinates, proven on a real A1 mini file (skip_cubes.gcode.3mf, 3 cubes, 2026-12-15):
# bbox_objects of Metadata/plate_N.json are millimetres in bed coordinates, origin at the bed's front-left corner,
# X to the right, Y toward the back (printable_area 0x0..180x180). Evidence: (1) the bboxes equal the 3MF item
# translations (147.6,112 / 147.6,68 / 103.6,90) +-10 mm; (2) the G-code extrusions inside each object's
# M624..M625 block span X137.8-157.4 Y102.2-121.8 (first), Y58.2-77.8 (second), X93.8-113.4 Y80.2-99.8 (third),
# in the same order as bbox_objects, unmirrored; (3) Metadata/top_1.png (512 px over 180 mm, looking down, front
# edge at the image bottom) draws the cubes at x px 391/391/266 and top y px 165/290/227 = (180 - y1) * 2.84.
# Klipper (exclude_object polygons, axis limits) uses the same machine coordinates: Y grows toward the back.
# So on a map seen from above with the front at the bottom: map_x = x - bed_x0, map_y = bed_y1 - y.

def plate_place(bbox, bed, around):
    """(map rect [x, y, w, h], words) of one object.

    bbox: [x0, y0, x1, y1] in bed mm (front-left origin, Y toward the back). bed: [x0, y0, x1, y1] drawn as the map,
    its top-left at (0, 0) with the front edge at the bottom. around: [x0, y0, x1, y1], the range of every object's
    centre; words say where this object sits within it ("back right", "middle left", "front", "centre"), so copies
    with one name can be told apart."""
    x0, y0, x1, y1 = bbox
    rect = [round(x0 - bed[0], 2), round(bed[3] - y1, 2), round(x1 - x0, 2), round(y1 - y0, 2)]
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2

    def side(v, lo, hi, low, high):
        span = hi - lo
        if span < 1:
            return None  # every object at the same height on this axis: the axis says nothing
        mid = (lo + hi) / 2
        return "middle" if abs(v - mid) <= span / 6 else (high if v > mid else low)
    depth, width = side(cy, around[1], around[3], "front", "back"), side(cx, around[0], around[2], "left", "right")
    words = " ".join(w for w in (depth, width) if w) or "centre"
    return rect, ("centre" if words == "middle middle" else words)


def plate_map(objects, bed):
    """objects with "map" ({"rect", "points"}) and "where", plus the box drawn: the bed, else the objects' extent."""
    boxed = [o for o in objects if o.get("bbox")]
    if not boxed:
        return objects, None
    if bed is None:  # bed size unknown: the objects' extent with a margin, still front at the bottom
        bed = [min(o["bbox"][0] for o in boxed) - 10, min(o["bbox"][1] for o in boxed) - 10,
               max(o["bbox"][2] for o in boxed) + 10, max(o["bbox"][3] for o in boxed) + 10]
    centres = [((o["bbox"][0] + o["bbox"][2]) / 2, (o["bbox"][1] + o["bbox"][3]) / 2) for o in boxed]
    around = [min(c[0] for c in centres), min(c[1] for c in centres), max(c[0] for c in centres), max(c[1] for c in centres)]
    out = []
    for o in objects:
        if not o.get("bbox"):
            out.append({**o, "map": None, "where": None})
            continue
        rect, words = plate_place(o["bbox"], bed, around)
        points = [[round(p[0] - bed[0], 2), round(bed[3] - p[1], 2)] for p in o["polygon"]] if o.get("polygon") else None
        out.append({**o, "map": {"rect": rect, "points": points}, "where": words})
    return out, [0, 0, round(bed[2] - bed[0], 2), round(bed[3] - bed[1], 2)]


def bed_of_printer(alias, link, snapshot):
    """[x0, y0, x1, y1] of the printer's bed in mm, or None: Klipper from its axis limits, Bambu from its model."""
    axes = snapshot.get("axes") if isinstance(link, MoonrakerLink) else None
    if axes:
        lo, hi = axes.get("min") or [], axes.get("max") or []
        if len(lo) >= 2 and len(hi) >= 2 and all(type(v) in (int, float) for v in (*lo[:2], *hi[:2])) and hi[0] > 0 < hi[1]:
            return [max(0, lo[0]), max(0, lo[1]), hi[0], hi[1]]
        return None
    try:
        added = onboard.load_store(store_path()).get(alias) or {}
    except KeyError:  # no STATE_DIRECTORY
        added = {}
    return onboard.bed_of(added.get("model") or onboard.model_from_serial(getattr(link, "serial", None)))


def tool_print_objects(args):
    """Objects of the print running now (id, label, footprint, skipped), with the plate picture. Never raises for a missing list."""
    printer_id(args)
    alias = args["printer"]
    link = link_of(alias)
    pretty = app_names_models()[0].get(alias, alias)
    snapshot = link.snapshot()
    if snapshot.get("state") not in ("RUNNING", "PAUSE"):
        forget_objects(alias)  # no print running: whatever was cached belongs to a finished run
    job = snapshot.get("subtask_name")
    for store in (OBJECTS_CACHE, SKIPPED):
        for key in [k for k in list(store) if k[0] == alias and k[1] != job]:
            store.pop(key, None)  # the job changed
    objects, png, note = read_objects(alias, link, snapshot, pretty)
    objects, plate = plate_map(objects, bed_of_printer(alias, link, snapshot) if objects else None)
    return as_text({"objects": objects, "plate": plate, "image": png, "note": note})


def tool_print_preview(args):
    """Image of the job printing now, for the Status tab's second page; None when nothing is printing."""
    printer_id(args)
    alias = args["printer"]
    link = link_of(alias)
    snapshot = link.snapshot()
    job = snapshot.get("subtask_name")
    if snapshot.get("state") not in ("RUNNING", "PAUSE") or not job:
        return as_text({"png": None, "name": None})
    cached = PREVIEWS.get((alias, job))
    if cached:
        return as_text(cached)
    if isinstance(link, MoonrakerLink):
        with link.lock:
            filename = (link.raw.get("print_stats") or {}).get("filename")
        thumb = link.thumbnail(filename) if filename else None
        png = base64.b64encode(thumb).decode() if thumb else None
    else:
        png = bambu_preview(alias, job)
    result = {"png": png, "name": job}
    if png:
        if len(PREVIEWS) > 200:  # ponytail: one entry per job, cleared wholesale; a real cache if it ever matters
            PREVIEWS.clear()
        PREVIEWS[(alias, job)] = result
    return as_text(result)


def upload_file(name, data):
    if not re.fullmatch(r"[\w.-]{1,120}\.gcode\.3mf", name):
        raise ToolError("Invalid file name: use letters, numbers, . _ - and end with .gcode.3mf")
    facts = inspect_3mf(data)
    with DB:
        DB.execute("INSERT OR IGNORE INTO settings (printer, key, value) SELECT '', 'file_seq', COALESCE(MAX(file_id), 0) FROM uploads")
        file_id = int(DB.execute("SELECT value FROM settings WHERE printer='' AND key='file_seq'").fetchone()[0]) + 1
        DB.execute("UPDATE settings SET value=? WHERE printer='' AND key='file_seq'", (file_id,))
    try:
        library.save(file_id, data)
    except OSError:
        raise ToolError("Could not save the file on the server") from None
    with DB:
        DB.execute(
            "INSERT INTO uploads (file_id, name, model, nozzle, filament, time_s, weight_g, plate) VALUES (?,?,?,?,?,?,?,?)",
            (file_id, name, facts["model"], facts["nozzle"], facts["filament"], facts["time_s"], facts["weight_g"], facts["plate"]),
        )
    ids_newest_first = [r[0] for r in DB.execute("SELECT file_id FROM uploads ORDER BY file_id DESC").fetchall()]
    pruned = library.prune(ids_newest_first, keep=queued_file_ids() | reachable_file_ids())
    if pruned:
        marks = ",".join("?" * len(pruned))
        with DB:
            DB.execute(f"DELETE FROM uploads WHERE file_id IN ({marks})", pruned)
    return {"file_id": file_id, "name": name, **facts}


def load_upload(file_id):
    row = None
    if type(file_id) is int:
        row = DB.execute("SELECT name, model, nozzle, filament, time_s, weight_g, plate FROM uploads WHERE file_id=?", (file_id,)).fetchone()
    if row is None:
        raise ToolError("This file is not on Pygmy: upload or slice it first")
    return dict(zip(("name", "model", "nozzle", "filament", "time_s", "weight_g", "plate"), row))


def plate_mismatch(alias, upload):
    """The file's plate against the one declared in the app. Files sliced before the check carry no plate."""
    wanted = upload.get("plate")
    if wanted is None or isinstance(link_of(alias), MoonrakerLink):  # Klipper beds are not Bambu plates
        return None
    mounted = plate_type(alias)
    if mounted is None:
        return f"This file needs the {wanted} plate: say which plate is on the printer"
    if mounted != wanted:
        return f"The {mounted} plate is set, this file needs the {wanted} plate"
    return None


def feed_for(upload, raw, color):
    """(feed, note): AMS tray index or 254 (external), for whatever is attached now. ValueError if nothing fits."""
    tray = (raw.get("vt_tray") or [{}])[0] or {}
    return onboard.pick_feed(upload["filament"], color, onboard.ams_trays(raw.get("ams")),
                             {"material": tray.get("tray_type"), "color": tray.get("tray_color")})


def filaments_of(data):
    """Every filament in a sliced 3mf's bytes: [{"id", "type", "color"}], id 1-based. Empty when unreadable."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            info = metadata(archive, "Metadata/slice_info.config").decode()
    except (zipfile.BadZipFile, KeyError, ToolError, OSError):
        return []
    out = []
    for tag in re.findall(r"<filament\b[^>]*>", info):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        try:
            fid = int(attrs["id"])
        except (KeyError, ValueError):
            fid = len(out) + 1
        out.append({"id": fid, "type": attrs.get("type", ""), "color": attrs.get("color", "")})
    return out


def upload_filaments(file_id):
    """Every filament in the stored 3mf: [{"id", "type", "color"}], id 1-based. Empty when unreadable."""
    if DB is None:
        return []
    try:
        data = library.read(file_id)
    except FileNotFoundError:
        return []
    return filaments_of(data)


def upload_color(file_id):
    """The plate's filament colour from the stored 3mf, or None."""
    for filament in upload_filaments(file_id):
        match = re.match(r"#[0-9A-Fa-f]{6}", filament["color"])
        if match:
            return match[0]
    return None


def slot_index(slot):
    """'A1'..'D4' or 'HT1'..'HT9' -> AMS tray index, anything else (the external spool) -> 254."""
    if isinstance(slot, str) and re.fullmatch(r"[A-D][1-4]", slot):
        return (ord(slot[0]) - 65) * 4 + int(slot[1]) - 1
    ht = re.fullmatch(r"HT([1-9])", slot) if isinstance(slot, str) else None
    if ht:
        return (127 + int(ht.group(1))) * 4
    return 254


def pick_slot(slot, file_id, raw):
    """Store the AMS tray the agent chose for this one-filament file, like Print now; ToolError naming what is loaded."""
    slot = str(slot).strip().upper()
    slot = "HT1" if slot == "HT" else slot
    if slot != "EXTERNAL" and not re.fullmatch(r"[A-D][1-4]|HT[1-9]", slot):
        raise ToolError(f"Unknown slot {slot}: use A1..D4, HT, HT1..HT9 or external")
    index = slot_index(slot)
    filaments = upload_filaments(file_id)
    if len(filaments) != 1:
        raise ToolError(f"slot works for one-filament files; this file has {len(filaments)} filaments:"
                        " pick the slots in Print now")
    needed = (filaments[0]["type"] or "").upper()
    if index == 254:
        held, name = ((raw.get("vt_tray") or [{}])[0] or {}).get("tray_type"), "External spool"
    else:
        tray = next((t for t in onboard.ams_trays(raw.get("ams")) if t["index"] == index), None)
        held, name = (tray["material"] if tray else None), f"Slot {slot}"
    if (held or "").upper() != needed:
        raise ToolError(f"{name} {'holds ' + held if held else 'is empty'}, the file needs {needed}")
    if DB is not None:
        DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([index]), file_id))
        DB.commit()
    return index


def chosen_feed(file_id, raw):
    """The trays picked in Print now for this file, checked against what is loaded now; None when nothing was picked.

    ValueError (English, for the app) when a picked slot is now empty or holds another material.
    """
    row = DB.execute("SELECT feed FROM uploads WHERE file_id=?", (file_id,)).fetchone() if DB is not None else None
    if not row or not row[0]:
        return None
    feed = tuple(json.loads(row[0]))
    trays = {t["index"]: t for t in onboard.ams_trays(raw.get("ams"))}
    for f in upload_filaments(file_id):
        if f["id"] > len(feed):
            raise ValueError("This file does not match the spools picked for it: slice it again")
        index = feed[f["id"] - 1]
        if index == 254:
            continue  # external spool or no AMS: one spool, checked by type below
        tray = trays.get(index)
        name = f"AMS slot {onboard.slot_name(index // 4, index % 4)}"
        if tray is None:
            raise ValueError(f"{name} is empty now: load it or slice again")
        if (tray.get("material") or "").upper() != (f["type"] or "").upper():
            raise ValueError(f"{name} now holds {tray.get('material')}, the file needs {f['type']}: slice again")
    return feed


def hex_color(color):
    """'#RRGGBB' from a file colour (#RRGGBB) or a tray colour (RRGGBBAA); None when unknown."""
    match = re.match(r"#?([0-9A-Fa-f]{6})", color or "")
    return "#" + match[1].upper() if match else None


def slot_id(index):
    """AMS tray index -> slot id as the app draws it ('A1', 'HT1'); 254 -> 'external'."""
    return "external" if index == 254 else onboard.slot_name(index // 4, index % 4)


def slot_label(slot):
    """'A2' -> 'AMS 1 slot 2', 'HT1' -> 'AMS HT1', 'external' -> 'External spool'."""
    if slot == "external":
        return "External spool"
    match = re.fullmatch(r"([A-D])([1-4])", slot)
    return f"AMS {ord(match[1]) - 64} slot {match[2]}" if match else f"AMS {slot}"


def norm_slot(slot):
    """A slot id as the SLOT schema takes it (A2, b1, HT, external) -> 'A2' / 'HT1' / 'external'. ValueError otherwise."""
    s = str(slot).strip().upper()
    s = "HT1" if s == "HT" else s
    if s == "EXTERNAL":
        return "external"
    if not re.fullmatch(r"[A-D][1-4]|HT[1-9]\d*", s):
        raise ValueError(f"Unknown slot {slot}: use A1..D4, HT, HT1..HT9 or external")
    return s


def plate_filaments(filaments, upload, color):
    """The plate's filaments; one from the file's summary when the 3mf lists none."""
    return filaments or [{"id": 1, "type": upload.get("filament") or "", "color": color or ""}]


def spool_sheet(alias, raw, upload, color, filaments, stored=None):
    """{"feed", "trays", "fixed"} for the start sheet: the spool per colour, preset to `stored` (Print now) else automatic."""
    filaments = plate_filaments(filaments, upload, color)
    vt = (raw.get("vt_tray") or [{}])[0] or {}
    ams = onboard.ams_trays(raw.get("ams"))
    one = lambda: [{"index": 0, "type": upload.get("filament") or filaments[0]["type"],  # noqa: E731
                    "color": hex_color(color or filaments[0]["color"]), "slot": "external", "auto": "external"}]
    if isinstance(link_of(alias), MoonrakerLink):
        return {"feed": one(), "trays": [], "fixed": True}
    trays = [{"slot": t["slot"], "label": slot_label(t["slot"]), "type": t["material"], "color": hex_color(t["color"]),
              "empty": False} for t in ams]
    trays.append({"slot": "external", "label": "External spool", "type": vt.get("tray_type") or "",
                  "color": hex_color(vt.get("tray_color")), "empty": not vt.get("tray_type")})
    if not ams:
        return {"feed": one(), "trays": trays, "fixed": True}
    multi = len(filaments) > 1  # like Bambu: every colour of a multi-colour plate goes to an AMS tray, never the external spool
    if multi:
        trays.pop()
    if multi:  # the same mapping a confirm without slots sends; None: no AMS tray of that material, the app blocks
        autos, slots = multi_feed(filaments, raw), multi_feed(filaments, raw, stored)
    else:
        external = {"material": vt.get("tray_type"), "color": vt.get("tray_color")}
        try:
            autos = [onboard.pick_feed(filaments[0]["type"], filaments[0]["color"], ams, external)[0]]
        except ValueError:
            autos = [None]
        f = filaments[0]
        picked = stored[f["id"] - 1] if stored and f["id"] <= len(stored) else None
        slots = [picked if picked is not None else autos[0]]
    feed = []
    for f, auto, slot in zip(filaments, autos, slots):
        feed.append({"index": f["id"] - 1, "type": f["type"], "color": hex_color(f["color"]),
                     "slot": None if slot is None else slot_id(slot), "auto": None if auto is None else slot_id(auto)})
    return {"feed": feed, "trays": trays, "fixed": False}


def slots_feed(slots, filaments, raw):
    """The feed for the slots the user picked, one per filament in sheet order, checked against what is loaded now.

    None when every filament uses the external spool (the plain start). ValueError (English, with the reason) otherwise.
    """
    if not isinstance(slots, list) or not all(isinstance(s, str) for s in slots):
        raise ValueError("slots must be a list of slot ids like A1, HT1 or external")
    if len(slots) != len(filaments):
        raise ValueError(f"slots has {len(slots)} entries, this plate uses {len(filaments)} filaments")
    trays = {t["slot"]: t for t in onboard.ams_trays(raw.get("ams"))}
    vt = (raw.get("vt_tray") or [{}])[0] or {}
    feed = [None] * max(f["id"] for f in filaments)
    for f, slot in zip(filaments, slots):
        slot = norm_slot(slot)
        if slot == "external" and trays and len(filaments) > 1:
            raise ValueError("The external spool can't be used in a multi-colour print: pick an AMS slot")
        if slot == "external":
            held, index = vt.get("tray_type"), 254
        else:
            tray = trays.get(slot)
            held, index = (tray["material"], tray["index"]) if tray else (None, None)
        if not held:
            raise ValueError(f"{slot_label(slot)} is empty")
        if f["type"] and held.upper() != f["type"].upper():
            raise ValueError(f"{slot_label(slot)} holds {held}, colour {f['id']} needs {f['type']}")
        feed[f["id"] - 1] = index
    return None if all(i in (254, None) for i in feed) else tuple(feed)


def multi_feed(filaments, raw, stored=None):
    """The effective AMS tray per colour of a multi-colour plate, aligned with `filaments` (one list for the sheet and the start).

    Like Bambu, never the external spool: a saved pick (`stored`, tray index per filament id) wins while that tray
    still holds the colour's material; an external or stale pick falls back to the AMS tray of that material with
    the nearest colour. None: no AMS tray holds it.
    """
    trays = onboard.ams_trays(raw.get("ams"))
    held = {t["index"]: (t.get("material") or "").upper() for t in trays}
    out = []
    for f in filaments:
        picked = stored[f["id"] - 1] if stored and f["id"] <= len(stored) else None
        if picked not in held or (f["type"] and held[picked] != f["type"].upper()):
            picked = None  # external, empty now or another material: like no pick
        if picked is None:
            try:
                picked = onboard.pick_feed(f["type"], f["color"], trays, None)[0]
            except ValueError:
                picked = None
            if picked == 254:  # unknown material matched the empty external entry
                picked = None
        out.append(picked)
    return out


def multi_feed_tuple(filaments, raw, stored=None):
    """multi_feed as the MQTT mapping (index = filament id - 1). ValueError naming the first colour with no AMS tray."""
    picks = multi_feed(filaments, raw, stored)
    for f, index in zip(filaments, picks):
        if index is None:
            raise ValueError(f"Colour {f['id']} needs {f['type'] or 'its filament'}: no AMS slot holds it."
                             " Load it in the AMS or pick a slot")
    feed = [None] * max(f["id"] for f in filaments)
    for f, index in zip(filaments, picks):
        feed[f["id"] - 1] = index
    return tuple(feed)


def token_filaments(params):
    """The plate's filaments for the params a start token carries."""
    job = params.get("reprint")
    if job:
        return plate_filaments(job.get("filaments"), {"filament": job.get("filament")}, None)
    return plate_filaments(upload_filaments(params["file_id"]), load_upload(params["file_id"]), None)


def file_fits(profile, upload, raw, alias=None):
    """Model and mounted nozzle of a sliced file against a printer: None if it fits, else the reason."""
    expected = profile.get("slicer_model")
    # OrcaSlicer's MyKlipper presets write "Generic Klipper Printer" in the file for our "Other Klipper printer"
    same = upload["model"] == expected or (expected, upload["model"]) == ("Other Klipper printer", "Generic Klipper Printer")
    if not expected or not same:
        short = lambda m: str(m).removeprefix("Bambu Lab ")
        an = lambda m: ("an " if short(m)[:1].upper() in "AEIOU" else "a ") + short(m)
        return (f"this file was sliced for the {upload['model']}, but {alias or 'this printer'} is a {expected}. "
                f"Slice it again for the {short(expected)} or pick a printer that is {an(upload['model'])}.")
    if profile.get("kind") == "moonraker":
        return None  # Klipper: no MQTT nozzle to compare
    mounted = (raw.get("nozzles") or [{}])[0].get("nozzle_diameter")
    if mounted != upload["nozzle"]:
        return f"a {mounted} nozzle is mounted, but the file needs a {upload['nozzle']} nozzle"
    return None


def check_compatible(profile, upload, raw, color=None, file_id=None, filaments=None, alias=None):
    reason = file_fits(profile, upload, raw, alias)
    if reason:
        return reason
    if profile.get("kind") == "moonraker":
        return None  # Klipper: no AMS feed to compare; the ACE tool mapping is the user's macro
    ams = onboard.ams_trays(raw.get("ams"))
    if not ams and raw.get("tray_now") == NO_FILAMENT_TRAY:
        return "nessun filamento caricato"
    if not filaments:
        filaments = upload_filaments(file_id) if file_id is not None else []
    if ams and len(filaments) >= 2:
        return None  # like Bambu: the sheet opens, an unmatched colour shows there and blocks the start
    if file_id is not None:
        try:
            picked = chosen_feed(file_id, raw)
        except ValueError as err:
            return str(err)
        if picked is not None and any(i != 254 for i in picked):
            return None  # the spools picked in Print now, still loaded
        if picked is not None:
            ams = None  # one external spool: checked below like a printer without AMS
    if ams:
        try:
            feed_for(upload, raw, color)
        except (ValueError, ftps.UploadError) as err:
            return str(err)
        return None
    loaded = (raw.get("vt_tray") or [{}])[0].get("tray_type")
    if loaded != upload["filament"]:
        return f"{loaded or 'no filament'} is loaded, but the file needs {upload['filament']}"
    return None


def filament_note(alias, upload):
    """Spool check for the summary. It never blocks: the printer reports no grams, so the human checks the spool."""
    return "Residuo bobina non noto: controlla la bobina."


def stored_spool(alias):
    """The external spool set in the app for a printer that cannot store it (Klipper)."""
    if DB is None:
        return {}
    row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='spool'", (alias,)).fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def external_filament(alias, raw):
    tray = (raw.get("vt_tray") or [{}])[0]
    if not tray.get("tray_type") and isinstance(LINKS.get(alias), MoonrakerLink):
        # Klipper has no tray: the spool is the one set in the app.
        stored = stored_spool(alias)
        tray = {"tray_type": stored.get("material"), "tray_color": stored.get("color"),
                "tray_info_idx": stored.get("profile_id")}
    return {
        "slot": "external",
        "material": tray.get("tray_type") or None,
        "color": tray.get("tray_color") or None,
        "profile_id": tray.get("tray_info_idx") or None,
        "grams_remaining": None,
        "grams_source": "unknown",
    }


def printer_filaments(alias, raw):
    """The spools this printer can run, as exposed by tool_printer_info."""
    trays = onboard.ams_trays(raw.get("ams"))
    if trays:
        ext = external_filament(alias, raw)
        return [{**{k: t[k] for k in ("slot", "material", "color", "profile_id")}, "brand": None, "subtype": t["name"],
                 "color_name": None, "remain_pct": t["remain"], "grams_remaining": None, "grams_source": "unknown"}
                for t in trays] + ([ext] if ext["material"] else [])
    return [] if raw.get("tray_now") == NO_FILAMENT_TRAY else [external_filament(alias, raw)]


def slot_filament(alias, raw, slot):
    """The printer filament whose slot is `slot`, or ToolError. A slot without a filament id cannot be picked."""
    if not isinstance(slot, str) or not slot:
        raise ToolError("Set this spool in Filament first")
    for filament in printer_filaments(alias, raw):
        if filament["slot"] == slot:
            if not filament.get("profile_id"):
                raise ToolError("Set this spool in Filament first")
            return filament
    raise ToolError("Set this spool in Filament first")


def tool_list_printers(_args):
    """The printers Pygmy manages, for the app's picker: aliases, display names, models. No access codes."""
    names, models = app_names_models()
    try:
        store = onboard.load_store(store_path())
    except KeyError:  # no STATE_DIRECTORY
        store = {}
    custom = sorted(a for a, e in store.items() if model_from_cfg(e.get("model")))
    klipper = sorted(a for a, e in store.items() if onboard.is_klipper(e.get("model")))
    return as_text({"printers": sorted(CFG["printers"]), "names": names, "models": models, "custom": custom,
                    "klipper": klipper, "public_url": CFG.get("public_url", "")})


def tool_rename_printer(args):
    """New display name; for an Other Klipper printer also what it is (label). The alias stays."""
    alias, name = args["printer"], (args.get("name") or "").strip()
    if not name or len(name) > 40:
        raise ToolError("The name is 1 to 40 characters")
    with ADD_LOCK:
        store = app_added(alias)
        entry = store[alias]
        entry["name"] = name
        if model_from_cfg(entry.get("model")) and "label" in args:
            label = (args.get("label") or "").strip()[:60]
            entry.pop("label", None) if not label else entry.update(label=label)
        onboard.save_store(store_path(), store)
    if HA is not None:
        HA.add_alias(alias, name)
    return as_text({"ok": True})


def orca_file(alias):
    return Path(os.environ["STATE_DIRECTORY"]) / "orca" / f"{alias}.json"


def cloud_bundle_path():
    """The Orca Cloud account's filaments and processes: one set for every printer."""
    return Path(os.environ["STATE_DIRECTORY"]) / "orca" / "_cloud.json"


def load_cloud_bundle():
    """{"filaments", "processes"} as user_bundle leaves them; empty when the file is missing or unreadable."""
    empty = {"filaments": {}, "processes": {}}
    try:
        data = json.loads(cloud_bundle_path().read_text())
    except (KeyError, OSError, ValueError):
        return empty
    if not isinstance(data, dict):
        return empty
    return {key: (data.get(key) if isinstance(data.get(key), dict) else {}) for key in empty}


def user_chain(name, pool, seen=()):
    """A user preset with the user presets it inherits from merged in; `inherits` ends on a system preset."""
    preset = pool[name]
    parent = preset.get("inherits")
    if parent in pool and parent != name and parent not in seen:
        base = user_chain(parent, pool, seen + (name,))
        return {**base, **{k: v for k, v in preset.items() if k != "inherits"}, "inherits": base.get("inherits")}
    return dict(preset)


FILAMENT_TYPE = re.compile(r"\b(PLA|PETG|ABS|ASA|TPU|PA|PC|PVA|HIPS|PET)\b", re.I)


def filament_type_of(preset):
    ft = preset.get("filament_type")
    if ft:
        return str(ft[0] if isinstance(ft, list) else ft).upper()
    m = FILAMENT_TYPE.search(f"{preset.get('name', '')} {preset.get('inherits', '')}")
    return m.group(1).upper() if m else None


def pick_user_machine(machines, nozzle):
    names = sorted(machines)
    if nozzle:
        want = f"{float(nozzle):g}"
        hit = [n for n in names if want in (user_chain(n, machines).get("nozzle_diameter") or []) or f"{want} nozzle" in n]
        if hit:
            return hit[0]
    return names[0]


def user_preset_pools(printer):
    """(bundle, machines, processes, filaments) for this printer: its own uploaded bundle plus the global
    Orca Cloud one. The printer's own preset wins when both carry the same name."""
    try:
        data = json.loads(orca_file(printer).read_text())
    except (KeyError, OSError, ValueError, AttributeError):
        data = {}
    data = data if isinstance(data, dict) else {}
    cloud = load_cloud_bundle()

    def pool(key):
        own = data.get(key)
        return {**cloud[key], **(own if isinstance(own, dict) else {})}

    machines = data.get("machines")
    return data, machines if isinstance(machines, dict) else {}, pool("processes"), pool("filaments")


def user_presets_for(printer, filaments):
    """The user's Orca presets for this printer, or None (then the built-in profile slices).
    The machine always comes from the printer; only a bundle uploaded for this printer brings a user machine."""
    data, machines, procs, fils = user_preset_pools(printer)
    name = data.get("machine")
    machine = user_chain(name, machines) if name in machines else None
    if machine and not machine.get("inherits"):  # nothing to hang the machine on: the printer's own preset stays
        machine = None
    if machine:
        processes = {n: user_chain(n, procs) for n, p in procs.items() if name in (p.get("compatible_printers") or [])}
    else:
        processes = {n: user_chain(n, procs) for n in procs}
    if not machine and not procs and not fils:
        return None  # no user profile at all: keep the built-in path, which an older slicerd understands
    loaded, chosen = data.get("loaded"), []
    for f in filaments:  # the spool set in Filaments: one of the user's presets, or a system one by id
        fid = f.get("filament_id") or ""
        own = fid[len(USER_SPOOL):] if fid.startswith(USER_SPOOL) else (loaded if not fid else None)  # loaded: before Filaments
        if own in fils:
            flat = user_chain(own, fils)
            chosen.append({**flat, "_type": filament_type_of(flat) or f.get("filament_type") or "PLA"})
        else:
            chosen.append({"_type": f.get("filament_type") or "PLA", "_id": fid or None, "_name": f.get("filament_name")})
    out = {"processes": processes, "filaments": chosen}
    if machine:
        out = {"parent": machine["inherits"], "machine": machine, **out}
    return out


def apply_default_process(printer, user, choices):
    """No process picked in Print now: the printer's default print profile, if it is still one of the user's."""
    if choices.get("process") is None and user:
        name = default_process_of(printer)
        if name in user["processes"]:
            choices["process"] = name


def default_process_of(alias):
    """The print profile Standard uses on this printer, or None (also without a database, as in status tests)."""
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='pygmy_default_process'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):
        return None
    return row[0] if row else None


def tool_orca_profiles(args):
    """Upload (bundle_b64), pick the loaded filament (loaded), or just read the state. Klipper printers only."""
    import base64
    alias = args["printer"]
    store = app_added(alias)
    if not onboard.is_klipper(store[alias].get("model")):
        raise ToolError("Your own Orca profiles are for Klipper printers")
    path = orca_file(alias)
    with ADD_LOCK:
        if args.get("bundle_b64"):
            try:
                raw = base64.b64decode(args["bundle_b64"], validate=True)
            except (ValueError, TypeError):
                raise ToolError("Not an Orca preset bundle") from None
            if len(raw) > 20_000_000:
                raise ToolError("The file is over 20 MB")
            try:
                bundle = slicer.user_bundle(raw)
            except slicer.SliceError as err:
                raise ToolError(str(err)) from None
            wanted = args.get("machine")
            if wanted:
                if wanted not in bundle["machines"]:
                    raise ToolError("Unknown printer profile")
                bundle["machine"] = wanted  # the sync tool knows which preset belongs to this printer
            elif bundle["machines"]:
                bundle["machine"] = pick_user_machine(bundle["machines"], cfg_nozzle(alias))
            else:  # filaments and processes only: they now come from the global Orca Cloud bundle
                raise ToolError("No printer profile in this file: export it from OrcaSlicer with File, Export, Export Preset Bundle")
            try:  # a re-upload keeps the chosen filament when the new bundle still has it
                loaded = json.loads(path.read_text()).get("loaded")
            except (OSError, ValueError):
                loaded = None
            if loaded in bundle["filaments"]:
                bundle["loaded"] = loaded
            path.parent.mkdir(exist_ok=True)
            path.write_text(json.dumps(bundle))
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return as_text({"machine": None, "filaments": [], "loaded": None})
        if "loaded" in args:
            name = args.get("loaded") or None
            if name and name not in data["filaments"]:
                raise ToolError("Unknown filament profile")
            data["loaded"] = name
            path.write_text(json.dumps(data))
        if args.get("remove"):
            path.unlink()
            return as_text({"machine": None, "filaments": [], "loaded": None})
    return as_text({"machine": data["machine"], "filaments": sorted(data["filaments"]), "loaded": data.get("loaded")})


ORCA_CLOUD_EVERY_S = 600
_ORCA_CLOUD_DIGEST = {}


def orca_cloud_sync():
    """Keep the account's filaments and processes in _cloud.json; the account is global, machines never come from it."""
    data = slicer.orca_user()
    if not data:
        return
    digest = hashlib.sha256(data).hexdigest()
    if _ORCA_CLOUD_DIGEST.get("bundle") == digest:
        return
    try:
        bundle = slicer.user_bundle(data)
    except slicer.SliceError:
        return
    path = cloud_bundle_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"filaments": bundle["filaments"], "processes": bundle["processes"]}))
    tmp.replace(path)  # atomic: a reader never sees half a file
    _ORCA_CLOUD_DIGEST["bundle"] = digest
    print(f"orca cloud: {len(bundle['filaments'])} filaments, {len(bundle['processes'])} processes", flush=True)


def watch_orca_cloud():
    while True:
        time.sleep(ORCA_CLOUD_EVERY_S)
        if not slicer.configured():  # no slicer on this install: nothing to sync, nothing to log
            continue
        try:
            orca_cloud_sync()
        except Exception as err:  # the slicer may be down: try again next round
            print(f"orca cloud: {type(err).__name__}", flush=True)


def tool_orca_cloud(args):
    """Orca Cloud through the slicer: status and the sign-in window. Global, no printer argument."""
    action = args.get("action") or "status"
    try:
        if action == "login":
            slicer.orca_login("start", provider=args.get("provider") or "google",
                              email=args.get("email") or "", password=args.get("password") or "")
        if action == "logout":
            slicer.orca_login("logout")
            _ORCA_CLOUD_DIGEST.clear()
            try:
                cloud_bundle_path().unlink()
            except (KeyError, OSError):
                pass
        if action == "login_paste":
            slicer.orca_login("finish", url=args.get("url") or "")
        if action == "login_done":
            slicer.orca_login("stop")
        status = slicer.orca_status()
        if action == "status" and status.get("logged_in"):
            orca_cloud_sync()  # cheap when nothing changed: the digest skips it
    except slicer.SliceError as err:
        raise ToolError(str(err)) from None
    bundle = load_cloud_bundle()
    return as_text({"logged_in": bool(status.get("logged_in")), "login_open": bool(status.get("login_open")),
                    "login_state": status.get("state"), "login_link": status.get("url"),
                    "login_error": status.get("error"),
                    "filaments": len(bundle["filaments"]), "processes": len(bundle["processes"])})


def cfg_nozzle(printer):
    nozzle = (cfg_machine_of(printer) or {}).get("nozzle_diameter") or [None]
    return float(nozzle[0]) if nozzle[0] else None


def cfg_machine_of(printer):
    """printer.cfg overrides for the slicer, only for an Other Klipper printer."""
    try:
        entry = onboard.load_store(store_path()).get(printer) or {}
    except KeyError:
        return None
    return entry.get("machine") if model_from_cfg(entry.get("model")) else None


def tool_printer_info(args):
    printer_id(args)
    alias = args["printer"]
    file_id = args.get("file_id")
    if file_id is not None and (type(file_id) is not int or DB is None or DB.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None):
        raise ToolError("File not found")
    raw = read_status(alias)
    try:
        model = load_profile(alias).get("model")
    except ToolError:
        model = None
    try:
        slicer_model = load_profile(alias).get("slicer_model")
    except ToolError:
        slicer_model = None
    reason = blocked_reason("start", raw)
    if reason is None and DB is not None:  # same rule as the command itself: a late stop on Klipper settles here too
        try:
            assert_unlocked(alias, "start")
        except ToolError:
            reason = "the last command's outcome is unknown: run recheck"
    nozzle = (raw.get("nozzles") or [{}])[0]
    # The printer keeps reporting the last filament after an unload, so 255 must hide it.
    # ponytail: external spool only, like check_compatible; add AMS trays once one is connected and its data can be seen.
    filaments = printer_filaments(alias, raw)
    names, models = app_names_models()
    options = {}
    if flow_cali_shown(alias, raw):
        options["pygmy_flow_cali"] = flow_cali(alias)
    return as_text({
        "printer": alias,
        "available_printers": sorted(CFG["printers"]),
        "ha_share": ha_shared(alias),
        "names": names,
        "models": models,
        "profile": profile_of(alias),
        "model": model,
        "slicer_model": slicer_model,
        "tested": tested_model(alias),
        # Klipper reports no nozzle: the one in its machine config (what the slicer uses) is shown instead.
        "nozzle": {"diameter": nozzle.get("nozzle_diameter") or cfg_nozzle(alias), "type": nozzle.get("nozzle_type") or None},
        "ams_present": bool(raw.get("ams")),
        "filaments": filaments,
        "slicer": slicer.available(),
        "orca_cad": bool(CFG.get("orca_wake_url")),
        "default_slot": filaments[0]["slot"] if filaments else None,
        "connected": raw.get("connected"),
        "power": power_state(alias),
        "auto_off": auto_off_get(alias),
        "state": raw.get("state"),
        "free": reason is None,
        "not_free_reason": reason,
        "awaiting_plate_clear": DB is not None and plate_clear_pending(alias),
        "attention": attention(raw, alias),
        "plate": plate_state(raw),
        "plate_type": plate_type(alias) if DB is not None else None,
        "choices": {"nozzle_diameters": NOZZLE_DIAMETERS, "nozzle_types": NOZZLE_TYPES, "plate_types": PLATE_TYPES,
                    "spool_profiles": spool_profiles(alias),
                    "user_processes": sorted(user_preset_pools(alias)[2]),
                    "default_process": default_process_of(alias)},
        **({"options": options} if options else {}),
        **({"fits": file_fits(load_profile(alias), load_upload(file_id), raw, alias)} if file_id is not None else {}),
    })


def plate_state(raw):
    """No plate sensor: only a running print is known. Otherwise whoever asks looks at plate_photo."""
    if raw.get("connected") is True and raw.get("state") not in ACTIONS["start"]["from"]:
        return {"state": "occupied", "reason": f"stampante nello stato {raw.get('state')}"}
    return {"state": "unknown", "reason": "decidi dalla foto con plate_photo"}


def store_photo(jpeg, base=None):
    now = time.time()
    for photo_id in [k for k, v in PHOTOS.items() if v[0] <= now]:
        del PHOTOS[photo_id]
    photo_id = secrets.token_urlsafe(24)
    PHOTOS[photo_id] = (now + TOKEN_TTL_S, jpeg)
    return f"{base or CFG.get('public_url') or CFG.get('local_url', '')}/photo/{photo_id}"


def tool_prepare_print_start(args):
    pid = printer_id(args)
    alias = args["printer"]
    require_support(alias, "start")
    file_id = args.get("file_id")
    upload = load_upload(file_id)
    try:
        data = library.read(file_id)
    except FileNotFoundError:
        data = b""
    thumb = plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", True) if data else None
    return start_sheet(alias, pid, upload, upload_color(file_id), file_id,
                       {"file_id": args["file_id"]}, args.get("slot"), filaments_of(data) if data else [], thumb)


def stored_feed(file_id):
    """The trays Print now (or a chosen slot) stored for this file, unchecked; None when nothing was picked."""
    row = DB.execute("SELECT feed FROM uploads WHERE file_id=?", (file_id,)).fetchone() if DB is not None and file_id is not None else None
    return json.loads(row[0]) if row and row[0] else None


def start_sheet(alias, pid, upload, color, file_id, params, slot=None, filaments=(), thumb=None):
    """The checks, the plate photo and the confirm token of a print start; `params` is what the token carries.

    The answer carries feed/trays/fixed (the spool per colour, for the app) and thumb (base64 plate PNG or None).
    """
    with COMMAND_LOCK:
        assert_unlocked(alias)
        raw = read_status(alias)
        profile = load_profile(alias)
        if slot:
            pick_slot(slot, file_id, raw)
        reason = blocked_reason("start", raw) or check_compatible(profile, upload, raw, color, file_id, list(filaments), alias) or plate_mismatch(alias, upload)
        if reason:
            raise ToolError(f"Can't start on {alias}: {reason}")
        photo = start_photo_on(alias)
        jpeg = snapshot_jpeg(pid) if photo else None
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
        spools = spool_sheet(alias, raw, upload, color, list(filaments), stored_feed(file_id))
        photo_kw = {"photo_url": store_photo(jpeg)} if photo else {}
        text = issue_token(alias, "start", params, summary, **photo_kw, **spools, thumb=thumb)
        return [image_content(jpeg)] + text if photo else text


def _busy_reason(alias, raw):
    name = app_names_models()[0].get(alias, alias)
    state = raw.get("state")
    return f"{name} is paused" if state == "PAUSE" else f"{name} is printing" if state in ("RUNNING", "PREPARE") else None


def _reprint_download(alias, link, name):
    """(path, bytes) of a .3mf still on the Bambu printer, or None when it is not there. ToolError when the printer cannot be read."""
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    listing, _error, _reading = _printer_files_state(alias)
    if listing is not None:
        paths = [f["path"] for f in listing if f["name"] == name and f.get("path") and f.get("on_printer")]
    else:  # no listing yet: "not listed" is not "gone", so ask the printer for the file itself
        paths = [name, f"cache/{name}"]
    pretty = app_names_models()[0].get(alias, alias)
    lock = ftps_lock(alias)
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


def tool_prepare_reprint(args):
    """Print a file again: from the printer's own storage, else from Pygmy's copy. Same sheet and confirm as a new print."""
    pid = printer_id(args)
    alias = args["printer"]
    require_support(alias, "start")
    name = args.get("name")
    pretty = app_names_models()[0].get(alias, alias)
    klipper = isinstance(link_of(alias), MoonrakerLink)  # Klipper names are checked against its own listing, so dir/x.gcode works
    if (not isinstance(name, str) or not name.strip() or any(ord(c) < 32 for c in name)
            or (not klipper and (any(c in name for c in "/\\") or name.strip() == ".."))):
        raise ToolError("Invalid file name")
    raw = read_status(alias)
    reason = _busy_reason(alias, raw)  # before any download
    if reason:
        raise ToolError(f"Can't reprint: {reason}")
    assert_unlocked(alias)  # cheap refusals before any download
    reason = blocked_reason("start", raw)
    if reason:
        raise ToolError(f"Can't reprint: {reason}")
    link = link_of(alias)
    if isinstance(link, MoonrakerLink):
        files, _error, _reading = _printer_files_state(alias)
        if files is None:
            files = _read_klipper_files(link)
        if not any(f["name"] == name and f.get("path") for f in files):
            raise ToolError(f"Can't reprint: the file is no longer on {pretty}")
        with COMMAND_LOCK:
            assert_unlocked(alias)
            raw = read_status(alias)
            reason = blocked_reason("start", raw)
            if reason:
                raise ToolError(f"Can't start on {alias}: {reason}")
            photo = start_photo_on(alias)
            jpeg = snapshot_jpeg(pid) if photo else None
            summary = f"Reprint of '{name}' on {alias}." + (" Guarda la foto: il piatto deve essere libero." if photo else "")
            path = next(f["path"] for f in files if f["name"] == name and f.get("path"))
            try:
                png = link.thumbnail(path)
            except Exception:  # noqa: BLE001 - a missing picture never blocks the start
                png = None
            spools = spool_sheet(alias, raw, {"filament": None}, None, [])
            photo_kw = {"photo_url": store_photo(jpeg)} if photo else {}
            text = issue_token(alias, "start", {"reprint": {"name": name, "path": path}}, summary,
                               **photo_kw, **spools,
                               thumb=base64.b64encode(png).decode() if isinstance(png, bytes) else None)
            return [image_content(jpeg)] + text if photo else text
    found = _reprint_download(alias, link, name)
    if found is None:
        key = _job_key(name)
        newest = next((h for h in print_history(alias, 500) if _job_key(h["name"]) == key), None)  # the row printer_files shows
        file_id = newest["file_id"] if newest and newest["file_id"] and library.exists(newest["file_id"]) else None
        if file_id is None:
            raise ToolError(f"Can't reprint: the file is no longer on {pretty} and Pygmy has no copy")
        return tool_prepare_print_start({"printer": alias, "file_id": int(file_id)})
    path, data = found
    upload = {**inspect_3mf(data), "name": name}
    filaments = filaments_of(data)
    color = next((m[0] for f in filaments if (m := re.match(r"#[0-9A-Fa-f]{6}", f["color"]))), None)
    plate = sliced_plate(data)
    params = {"reprint": {"name": name, "path": path, "plate": plate, "filament": upload["filament"],
                          "filaments": filaments}}
    return start_sheet(alias, pid, upload, color, None, params, filaments=filaments,
                       thumb=plate_png(data, f"Metadata/plate_{plate}.png", True))


def tool_confirm_print_start(args):
    printer_id(args)
    alias = args["printer"]
    require_support(alias, "start")
    slots = args.get("slots")
    extra = None
    if slots is not None and not isinstance(link_of(alias), MoonrakerLink):  # Klipper: one spool, nothing to choose
        params = peek_token(args.get("token"), alias, "start")
        if params is not None:  # a bad token gets execute's usual refusal
            try:  # checked before the token is used: a refused choice keeps the sheet valid
                slots_feed(slots, token_filaments(params), read_status(alias))
            except ValueError as err:
                raise ToolError(f"Can't start on {alias}: {err}") from None
            extra = {"slots": slots}  # checked again at send time, against the AMS of that moment
    elif slots is None and not isinstance(link_of(alias), MoonrakerLink):
        params = peek_token(args.get("token"), alias, "start")
        filaments = token_filaments(params) if params is not None else []
        raw = read_status(alias) if len(filaments) >= 2 else {}
        if onboard.ams_trays(raw.get("ams")):
            try:  # what the start will send; the token stays valid: load the spool or pick the slots and confirm again
                multi_feed_tuple(filaments, raw, params.get("file_id") is not None and stored_feed(params["file_id"]) or None)
            except ValueError as err:
                raise ToolError(f"Can't start on {alias}: {err}") from None
    AXES.pop(alias, None)
    return command_reply(execute(alias, "start", None, args.get("idempotency_key"), token=args.get("token"), extra=extra))


# Where the head and bed may go, per model, measured on the real printer with the user watching.
# safe: an XY with nothing under the nozzle, where Z may go down without asking (None: always ask).
# keep_out: (x0, y0, x1, y1) the head must never enter nor cross. first: the first move after homing.
ENVELOPES = {
    # A1, 2026-11-10: head at the left end stop, bed fully forward, nothing under the gantry.
    "A1": {"x": (-48, 256), "y": (0, 256), "z": (0, 256), "safe": {"x": -48, "y": 256}, "keep_out": None,
           "first": {"x": -48, "y": 256, "z": 10}},
    # P1S (Alpha), 2026-11-12: X/Y 0-256 free, the bed bottoms out past Z 250 (noise at 256). The front-left
    # 18x28 corner (Bambu's bed_exclude_area) is the filament cutter: the head hit the wall there. 2 mm margin.
    # The bed is always under the nozzle, so every Z descent asks. P1P has the same frame.
    "P1": {"x": (0, 256), "y": (0, 256), "z": (0, 250), "safe": None, "keep_out": (0, 0, 20, 30),
           "first": {"x": 128, "y": 128, "z": 10},
           # The bed moves in Z (CoreXY): the app names the buttons after the bed.
           "bed_z": True},
    # A1 mini, 2026-11-13: Orca profile 180x180x180, no bed_exclude_area, bed slinger.
    "A1M": {"x": (0, 180), "y": (0, 180), "z": (0, 180), "safe": None, "keep_out": None,
            "first": {"x": 90, "y": 90, "z": 10}},
    # H2D, 2026-11-30, from Bambu Studio's "Bambu Lab H2D 0.4 nozzle" profile, no test on the printer:
    # extruder_printable_area left 0-325, right 25-350 (Y 0-320), heights 320/325. X is the span both nozzles
    # reach and Z the lower height, so a move is safe whichever nozzle is active. wrapping_exclude_area
    # (145-256, 310-326) is kept out with a 2 mm margin. CoreXY: the bed moves in Z and is always under the nozzle.
    # ponytail: profile-derived; Expert stays locked (not in TESTED_MODELS) until PYGMY_EXPERT_MODELS=O1D on a real H2D.
    "H2D": {"x": (25, 325), "y": (0, 320), "z": (0, 320), "safe": None, "keep_out": (143, 308, 258, 320),
            "first": {"x": 175, "y": 160, "z": 10}, "bed_z": True},
}
MODEL_ENVELOPE = {"N2S": "A1", "N1": "A1M", "C11": "P1", "C12": "P1", "O1D": "H2D"}
# Envelopes whose home_flag bits (X, Y, Z) are verified: there homed comes from the printer, not from Pygmy.
HOME_FLAG_ENVELOPES = {"P1"}
MOTION_BLOCKED = ("RUNNING", "PAUSE", "PREPARE", "SLICING")
HOME_GCODE = {"xy": "G28 X", "all": "G28"}
HOME_GCODE_KLIPPER = {"xy": "G28 X Y", "all": "G28"}  # `G28 X` alone is the Bambu quirk, not Klipper


def home_gcode(alias, axes):
    """The G-code that homes `axes` on this printer."""
    return (HOME_GCODE_KLIPPER if isinstance(LINKS.get(alias), MoonrakerLink) else HOME_GCODE)[axes]
# Feed rates, mm/min: the move duration the busy guard waits for follows from these.
XY_FEED, Z_FEED = 3000, 600
CLOCK = time.monotonic  # patched in tests
# Alias -> {"homed", "pos", "drops", "busy_until"}. In memory on purpose: a restart forgets the homing.
AXES = {}


def axes_of(alias, raw=None):
    """Axes state, reset whenever the link has dropped since it was written. Read the status first."""
    drops = link_of(alias).drops
    state = AXES.get(alias)
    if state is None or state["drops"] != drops:
        state = AXES[alias] = {"homed": False, "pos": dict.fromkeys("xyz"), "drops": drops}
    if raw is None:
        raw = read_status(alias)
    name = envelope_name_of(alias)
    if name == "KLIPPER":
        # The printer knows: homed_axes is "" until G28, and the position is real only when all three are homed.
        axes = raw.get("axes") or {}
        state["homed"] = set("xyz") <= set(axes.get("homed") or "")
        pos = axes.get("pos") or []
        known = state["homed"] and len(pos) >= 3 and None not in pos[:3]
        # pos known from the printer: the first move can name any single axis, Z is not a guess.
        state["pos"] = {axis: round(pos[i], 2) for i, axis in enumerate("xyz")} if known else dict.fromkeys("xyz")
    elif name in HOME_FLAG_ENVELOPES:
        # The printer knows: bits off mean motors released, so the position is lost exactly like on a drop.
        flag = raw.get("home_flag")
        state["homed"] = isinstance(flag, int) and (flag & 7) == 7
        if not state["homed"]:
            state["pos"] = dict.fromkeys("xyz")
    return state


def envelope_name_of(alias):
    """The measured envelope name of this printer's model, or None (then no motion at all)."""
    added = onboard.load_store(store_path()).get(alias) if os.environ.get("STATE_DIRECTORY") else None
    if added is None:  # not a printer added in the app: motion locked
        return None
    if isinstance(LINKS.get(alias), MoonrakerLink):  # Klipper: the limits come from the printer, per printer
        return "KLIPPER"
    return MODEL_ENVELOPE.get(added.get("model"))


def envelope_of(alias):
    name = envelope_name_of(alias)
    if name == "KLIPPER":
        axes = read_status(alias).get("axes")
        if not axes or len(axes.get("min") or []) < 3 or len(axes.get("max") or []) < 3:
            raise ToolError(f"{alias}: limiti assi non letti dalla stampante")
        (x0, y0, z0), (x1, y1, z1) = axes["min"], axes["max"]
        # The bed is always under the nozzle, so Z never goes negative even when Klipper's min does.
        return {"x": (x0, x1), "y": (y0, y1), "z": (max(0, z0), z1), "safe": None, "keep_out": None,
                "first": {"x": (x0 + x1) / 2, "y": (y0 + y1) / 2, "z": 10}}
    return ENVELOPES[name] if name else None


def motion_measured(alias):
    return envelope_of(alias) is not None


def crosses(start, end, box):
    """True if the straight XY move start -> end touches box (x0, y0, x1, y1) (Liang-Barsky)."""
    (x0, y0), (x1, y1) = start, end
    t0, t1, dx, dy = 0.0, 1.0, x1 - x0, y1 - y0
    for p, q in ((-dx, x0 - box[0]), (dx, box[2] - x0), (-dy, y0 - box[1]), (dy, box[3] - y0)):
        if p == 0:
            if q < 0:
                return False
        else:
            t = q / p
            if p < 0:
                t0 = max(t0, t)
            else:
                t1 = min(t1, t)
            if t0 > t1:
                return False
    return True


def motion_ready(name, alias):
    if not motion_measured(alias):
        # The A1's safe pose (X -48) would drive a P1's head into the frame.
        raise ToolError(f"{alias}: movimenti non ancora verificati su questo modello")
    assert_unlocked(alias)
    raw = read_status(alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} non connessa: movimento rifiutato")
    if raw.get("state") in MOTION_BLOCKED or raw.get("state") is None:
        raise ToolError(f"{alias} nello stato {raw.get('state')}: niente movimenti durante una stampa")
    state = axes_of(alias, raw)
    if CLOCK() < state.get("busy_until", 0):
        raise ToolError("Movimento precedente ancora in corso")
    return state, raw


def plate_unclear(alias, raw):
    """The plate is not marked clear: moving X/Y or homing all would touch it."""
    return plate_clear_pending(alias)


def mm(value):
    return f"{value:.3f}".rstrip("0").rstrip(".")


def plan_move(state, args, confirmed, env=None, plate=False):
    """G-code lines, the position after them and the seconds they take. Order: Z up, then X/Y, then Z down."""
    if not state["homed"]:
        raise ToolError("Assi non azzerati: fai prima prepare_home con axes='all'")
    target = {}
    for axis in "xyz":
        low, high = env[axis]
        value = args.get(axis)
        if value is None:
            continue
        if type(value) not in (int, float) or not low <= value <= high:
            raise ToolError(f"{axis} deve essere un numero tra {low} e {high} mm")
        target[axis] = value
    if not target:
        raise ToolError("Indica almeno un asse: x, y o z")
    if target.get("z", 1) < 1:
        raise ToolError("Z sotto 1 mm: Pygmy non scende così vicino al piatto")
    pos = state["pos"]
    if None in pos.values() and len(target) < 3:
        raise ToolError("Posizione non nota: il primo movimento dopo l'azzeramento deve dare x, y e z")
    after = {**pos, **target}
    z, current = target.get("z"), pos["z"]
    # Unknown Z (first move after homing): move Z first, and still require confirmation.
    up = z is not None and (current is None or z > current)
    down = z is not None and current is not None and z < current
    if current is None and not confirmed:
        raise ToolError("Primo movimento dopo l'azzeramento: Z non nota, usa prepare_move e confirm_move")
    moves_xy = "x" in target or "y" in target
    # X/Y run at the raised Z when Z goes up first, else at the current Z (also on the first move, Z unknown).
    if moves_xy and ((z if up else current) is None or (z if up else current) < 10):
        raise ToolError("Alza Z ad almeno 10 mm prima di muovere X/Y")
    if moves_xy and plate and not confirmed:
        raise ToolError("Piatto non liberato: muovere X/Y richiede prepare_move e confirm_move")
    box = env["keep_out"]
    if box:
        start = (pos["x"], pos["y"]) if None not in (pos["x"], pos["y"]) else None
        # Unknown start = just homed, head at the centre: from there no straight move reaches the corner box
        # without ending in it, so the end point is enough.
        if crosses(start or (after["x"], after["y"]), (after["x"], after["y"]), box):
            raise ToolError("Movimento nella zona del taglierino (angolo davanti a sinistra): rifiutato")
    safe = env["safe"]
    if down and not confirmed and (safe is None or (after["x"], after["y"]) != (safe["x"], safe["y"])):
        raise ToolError("Discesa di Z fuori dalla posa sicura: usa prepare_move e confirm_move")
    lines = ["G90", "G21"] + ([f"G1 Z{mm(z)} F600"] if up else [])
    xy = " ".join(f"{axis.upper()}{mm(target[axis])}" for axis in "xy" if axis in target)
    lines += ([f"G1 {xy} F3000"] if xy else []) + ([f"G1 Z{mm(z)} F600"] if down else [])
    xy_len = math.hypot(after["x"] - pos["x"], after["y"] - pos["y"]) if None not in (pos["x"], pos["y"]) else 0
    z_len = abs(after["z"] - pos["z"]) if None not in (pos["z"], after["z"]) else 0
    return lines, after, xy_len / (XY_FEED / 60) + z_len / (Z_FEED / 60)


def axes_params(args):
    return {axis: args[axis] for axis in "xyz" if args.get(axis) is not None}


def run_motion(name, args, action, params=None, confirmed=False):
    """Send one homing or move. `params` is None when the token carries it. Sent is the outcome: QoS 0, no echo to wait for."""
    printer_id(args)
    alias, key = args["printer"], args.get("idempotency_key")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with COMMAND_LOCK:
        previous = replay_of(key, alias, action, params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"{action} su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        state, raw = motion_ready(name, alias)
        if params is None:
            params = consume_token(args.get("token"), alias, action)
        plate = plate_unclear(alias, raw)
        if action == "home":
            if params["axes"] == "all" and plate:
                raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                                "Premi Plate is clear o fai solo Home XY")
            lines, after, seconds = [home_gcode(alias, params["axes"])], dict.fromkeys("xyz"), 0
        else:
            lines, after, seconds = plan_move(state, params, confirmed, envelope_of(alias), plate)
        text = "\n".join(lines)
        sent = link_of(alias).gcode(text)
        with DB:
            save(key, alias, action, params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        state["pos"] = after
        if action == "home" and params["axes"] == "all":
            state["homed"] = True
        if action == "move":  # one move at a time, until the head has had the time to get there
            state["busy_until"] = CLOCK() + seconds + 0.5
        return as_text({"printer": alias, "action": action, "outcome": "sent", "detail": text})


def tool_prepare_home(args):
    pid = printer_id(args)
    alias, axes = args["printer"], args.get("axes")
    with COMMAND_LOCK:
        _, raw = motion_ready("prepare_home", alias)
        if axes not in HOME_GCODE:
            raise ToolError("axes deve essere xy o all")
        if axes == "all" and plate_unclear(alias, raw):
            raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                            "Premi Plate is clear o fai solo Home XY")
        summary = (
            f"Azzeramento {axes} su {alias}: '{home_gcode(alias, axes)}'. Claude deve giudicare la foto prima di confermare. "
            "axes='xy' azzera solo X e Y, Z non si muove, il piatto scorre nel telaio e mostra oggetti nascosti. "
            "axes='all' esegue 'G28': Z tasta il piatto, che deve essere libero."
        )
        parts, photo = shot_parts(pid)
        return parts + issue_token(alias, "home", {"axes": axes}, summary, **photo)


def tool_confirm_home(args):
    return run_motion("confirm_home", args, "home")


def tool_move(args):
    return run_motion("move", args, "move", axes_params(args))


def tool_prepare_move(args):
    pid = printer_id(args)
    alias, params = args["printer"], axes_params(args)
    with COMMAND_LOCK:
        state, raw = motion_ready("prepare_move", alias)
        lines = plan_move(state, params, confirmed=True, env=envelope_of(alias),
                          plate=plate_unclear(alias, raw))[0]
        summary = f"Movimento su {alias}: {'; '.join(lines)}. Guarda la foto prima di confermare."
        parts, photo = shot_parts(pid)
        return parts + issue_token(alias, "move", params, summary, **photo)


def tool_confirm_move(args):
    return run_motion("confirm_move", args, "move", confirmed=True)


# Jog: relative moves on a Klipper printer, which reports its own position. The app's buttons.
JOG_FEED = {"x": XY_FEED, "y": XY_FEED, "z": Z_FEED}


def tool_jog(args):
    printer_id(args)
    alias, key = args["printer"], args.get("idempotency_key")
    axis, distance = args.get("axis"), args.get("distance")
    if envelope_name_of(alias) != "KLIPPER":
        raise ToolError("jog solo per stampanti Klipper")
    if axis not in JOG_FEED:
        raise ToolError("axis deve essere x, y o z")
    if type(distance) not in (int, float) or not -100 <= distance <= 100:
        raise ToolError("distance deve essere un numero tra -100 e 100 mm")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    params = {"axis": axis, "distance": distance}
    with COMMAND_LOCK:
        previous = replay_of(key, alias, "jog", params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"jog su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        assert_unlocked(alias)
        raw = read_status(alias)
        if raw.get("connected") is not True:
            raise ToolError(f"{alias} non connessa: movimento rifiutato")
        if raw.get("state") in MOTION_BLOCKED or raw.get("state") is None:
            raise ToolError(f"{alias} nello stato {raw.get('state')}: niente movimenti durante una stampa")
        state = axes_of(alias, raw)
        if CLOCK() < state.get("busy_until", 0):
            raise ToolError("Movimento precedente ancora in corso")
        live = raw.get("axes") or {}
        if axis not in set(live.get("homed") or ""):
            raise ToolError(f"Asse {axis.upper()} non azzerato: fai Home")
        pos = live.get("pos") or []
        current = pos["xyz".index(axis)] if "xyz".index(axis) < len(pos) else 0
        target = (current if type(current) in (int, float) else 0) + distance
        if axis == "z" and target < 1:
            raise ToolError("Z sotto 1 mm: Pygmy non scende cosi vicino al piatto")
        low, high = envelope_of(alias)[axis]
        if not low <= target <= high:
            raise ToolError(f"{axis.upper()} fuori area: il limite e' {low} - {high} mm")
        feed = JOG_FEED[axis]
        text = f"G91\nG1 {axis.upper()}{mm(distance)} F{feed}\nG90"
        sent = link_of(alias).gcode(text)
        with DB:
            save(key, alias, "jog", params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        state["busy_until"] = CLOCK() + abs(distance) / (feed / 60) + 0.5
        return as_text({"printer": alias, "action": "jog", "outcome": "sent", "detail": text})


def tool_home(args):
    """Direct homing on a Klipper printer: no photo token, the app's tap is the human yes."""
    printer_id(args)
    alias, key = args["printer"], args.get("idempotency_key")
    axes = args.get("axes")
    if envelope_name_of(alias) != "KLIPPER":
        raise ToolError("home solo per stampanti Klipper")
    if axes not in HOME_GCODE:
        raise ToolError("axes deve essere xy o all")
    params = {"axes": axes}
    with COMMAND_LOCK:
        previous = replay_of(key, alias, "home", params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"home su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        _, raw = motion_ready("home", alias)
        if axes == "all" and plate_unclear(alias, raw):
            raise ToolError("Piatto da liberare: l'azzeramento di Z tocca il piatto. "
                            "Premi Plate is clear o fai solo Home XY")
        text = home_gcode(alias, axes)
        sent = link_of(alias).gcode(text)
        with DB:
            save(key, alias, "home", params, "sent" if sent else "not_sent", text)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        return as_text({"printer": alias, "action": "home", "outcome": "sent", "detail": text})


def tool_motors_off(args):
    printer_id(args)
    alias = args["printer"]
    if envelope_name_of(alias) != "KLIPPER":
        raise ToolError("motors_off solo per stampanti Klipper")
    def send(_):
        return link_of(alias).gcode("M84"), "M84"
    return run_direct("motors_off", args, "motors_off", {}, parked, send,
                      after_sent=lambda name: AXES.pop(name, None))


def parked(s):
    """A state in which the printer is not moving: the opposite of MOTION_BLOCKED."""
    return s is not None and s not in MOTION_BLOCKED


def direct_ready(name, alias, allowed):
    """Common precondition for direct tools: unlocked, connected, allowed state."""
    assert_unlocked(alias)
    raw = read_status(alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} non connessa: movimento rifiutato")
    if callable(allowed):
        ok = allowed(raw.get("state"))
    else:
        ok = allowed is None or raw.get("state") in allowed
    if not ok:
        raise ToolError(f"{alias} nello stato {raw.get('state')}")
    return raw


def run_direct(name, args, action, params=None, allowed=None, send=None, after_sent=None):
    """Send one direct MQTT command with idempotency, replay and token handling.

    `params` is None when the token carries it. `send` returns (sent, detail); it must
    use the link's publish/gcode, which return False when the message did not leave.
    """
    printer_id(args)
    alias, key = args["printer"], args.get("idempotency_key")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with COMMAND_LOCK:
        previous = replay_of(key, alias, action, params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"{action} su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        direct_ready(name, alias, allowed)
        if params is None:
            params = consume_token(args.get("token"), alias, action)
        sent, detail = send(params)
        with DB:
            save(key, alias, action, params, "sent" if sent else "not_sent", detail)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        if after_sent:
            after_sent(alias)
        return as_text({"printer": alias, "action": action, "outcome": "sent", "detail": detail})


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
CALIBRATION_BITS = {"bed_leveling": 2, "vibration": 4, "motor_noise": 8}
LOAD_FILAMENT = {"print": {"command": "ams_change_filament", "ams_id": 255, "slot_id": 254,
                           "target": 254, "curr_temp": -1, "tar_temp": -1}}


def tool_set_print_speed(args):
    level = args.get("level")
    if type(level) is not int or level not in SPEED_LEVELS:
        raise ToolError("level deve essere un intero tra 1 e 4")
    params = {"level": level}
    def send(_):
        link = link_of(args["printer"])
        if isinstance(link, MoonrakerLink):
            return link.command("speed", level=level), f"M220 S{SPEED_PERCENT[level]}"
        payload = {"print": {"command": "print_speed", "param": str(level)}}
        return link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("set_print_speed", args, "print_speed", params, ("RUNNING", "PAUSE"), send)


def tool_set_fan(args):
    fan, percent = args.get("fan"), args.get("percent")
    if fan not in FAN_INDEX:
        raise ToolError("fan deve essere part, aux o chamber")
    if type(percent) is not int or not 0 <= percent <= 100:
        raise ToolError("percent deve essere un intero tra 0 e 100")
    params = {"fan": fan, "percent": percent}
    gcode = f"M106 P{FAN_INDEX[fan]} S{round(percent * 255 / 100)}"
    def send(_):
        link = link_of(args["printer"])
        if isinstance(link, MoonrakerLink):
            return link.command("fan", fan=fan, percent=percent), f"{fan} {percent}%"
        return link.gcode(gcode), gcode
    return run_direct("set_fan", args, "set_fan", params, None, send)


def tool_set_detector(args):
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
        return link_of(args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("set_detector", args, "set_detector", params, None, send)


def tool_set_print_option(args):
    option, enabled = args.get("option"), args.get("enabled")
    if str(option).startswith("filament_sensor:") and type(enabled) is bool:  # Klipper: SET_FILAMENT_SENSOR
        printer_id(args)
        link, name = link_of(args["printer"]), option.split(":", 1)[1]
        raw = getattr(link, "raw", {}) or {}
        if not isinstance(link, MoonrakerLink) or not re.fullmatch(r"[A-Za-z0-9_-]+", name) or not any(
                f"{kind} {name}" in raw for kind in ("filament_switch_sensor", "filament_motion_sensor")):
            raise ToolError("Unknown filament sensor")
        if not link.gcode(f"SET_FILAMENT_SENSOR SENSOR={name} ENABLE={1 if enabled else 0}"):
            raise ToolError("The printer did not take the command")
        return as_text({"printer": args["printer"], "option": option, "enabled": enabled, "outcome": "sent"})
    if option == "pygmy_flow_cali":  # Pygmy's own print-start setting
        printer_id(args)
        mode = args.get("mode")
        if mode not in FLOW_CALI_MODES:
            raise ToolError("mode deve essere auto, on o off")
        with DB:
            DB.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (args["printer"], option, mode))
        return as_text({"printer": args["printer"], "option": option, "mode": mode, "outcome": "saved"})
    if option == "pygmy_default_process":  # the print profile "Standard" uses on this printer; "" = the built-in one
        printer_id(args)
        process = args.get("process") or ""
        if not isinstance(process, str) or len(process) > 200:
            raise ToolError("process deve essere il nome di un profilo di stampa")
        with DB:
            if process:
                DB.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)", (args["printer"], option, process))
            else:
                DB.execute("DELETE FROM settings WHERE printer=? AND key=?", (args["printer"], option))
        return as_text({"printer": args["printer"], "option": option, "process": process, "outcome": "saved"})
    if option in ("pygmy_spaghetti", "pygmy_spaghetti_pause", "pygmy_start_photo") and type(enabled) is bool:  # Pygmy's own switches
        printer_id(args)
        with DB:
            DB.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?)",
                       (args["printer"], option, "on" if enabled else "off"))
        return as_text({"printer": args["printer"], "option": option, "enabled": enabled, "outcome": "saved"})
    if option not in PRINT_OPTIONS:
        raise ToolError("option deve essere un'opzione di stampa valida")
    if type(enabled) is not bool:
        raise ToolError("enabled deve essere true o false")
    payload = {"print": {"command": "print_option", option: enabled}}
    params = {"option": option, "enabled": enabled}
    def send(_):
        return link_of(args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("set_print_option", args, "set_print_option", params, None, send)


def tool_clear_errors(args):
    def send(_):
        link = link_of(args["printer"])
        if isinstance(link, MoonrakerLink):  # Klipper has no printer-side list to clean: forget the stored reason
            link.clear_error()
            return True, "clear_errors"
        sent = link.publish(with_sequence({"print": {"command": "clean_print_error"}}))
        if sent:
            link.publish(PUSHALL)
        return sent, "clean_print_error + pushall"
    return run_direct("clear_errors", args, "clear_errors", {}, None, send)


def tool_dismiss_spaghetti(args):
    printer_id(args)
    watch = WATCHES.get(args["printer"])
    if not watch or watch.print is None:
        raise ToolError("No print is being watched for spaghetti")
    watch.muted = True
    if watch.verdict in ("warning", "failure"):
        watch.verdict = "dismissed"
    return as_text({"printer": args["printer"], "spaghetti": "dismissed until this print ends"})


KLIPPER_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,128}")  # what slicers write; no space, newline or ; can reach a gcode line


def skip_check(alias, ids, read=None):
    """(ids, labels, total) to skip after every check, or ToolError. labels is None when the printer's list is unknown (Bambu only)."""
    link = link_of(alias)
    pretty = app_names_models()[0].get(alias, alias)
    klipper = isinstance(link, MoonrakerLink)
    snapshot = link.snapshot()
    ids = list(dict.fromkeys(ids))
    objects, _png, note = read or read_objects(alias, link, snapshot, pretty, with_image=False)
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


def tool_prepare_skip_objects(args):
    printer_id(args)
    alias = args["printer"]
    names, legacy = args.get("objects"), args.get("obj_ids")
    if names is not None and legacy is not None:
        raise ToolError("Give objects or obj_ids, not both")
    if legacy is not None:
        if isinstance(link_of(alias), MoonrakerLink):
            raise ToolError("This printer skips objects by name: use objects")
        if not isinstance(legacy, list) or not all(type(i) is int and i >= 0 for i in legacy):
            raise ToolError("Say which objects to skip")
        names = [str(i) for i in legacy]
    if not isinstance(names, list) or not names or not all(isinstance(i, str) and i for i in names):
        raise ToolError("Say which objects to skip")
    # read outside the global lock (an FTPS read must not hold it); a good list is cached, a failed read is reused below
    pretty = app_names_models()[0].get(alias, alias)
    warm = read_objects(alias, link_of(alias), link_of(alias).snapshot(), pretty, with_image=False)
    warm = None if warm[0] else warm
    with COMMAND_LOCK:
        direct_ready("prepare_skip_objects", alias, ("RUNNING", "PAUSE"))
        ids, labels, total = skip_check(alias, names, warm)
        if labels is None:
            summary = f"Salta gli oggetti {', '.join(ids)} su {alias}. Irreversibile. Pygmy could not check these ids."
        else:
            summary = f"Salta {len(ids)} di {total} oggetti su {alias} ({', '.join(labels)}). Irreversibile."
        brand = "klipper" if isinstance(link_of(alias), MoonrakerLink) else "bambu"
        return issue_token(alias, "skip_objects", {"objects": ids, "brand": brand, "checked": labels is not None,
                                                           "job": link_of(alias).snapshot().get("subtask_name")}, summary)


def tool_confirm_skip_objects(args):
    def send(params):
        alias = args["printer"]
        link = link_of(alias)
        job = link.snapshot().get("subtask_name")
        pretty = app_names_models()[0].get(alias, alias)
        if params.get("job") != job:
            raise ToolError(f"The print on {pretty} changed: open Skip objects again")
        ids, labels, _total = skip_check(alias, params["objects"])  # the list may have changed since prepare
        if params.get("checked") and labels is None:
            raise ToolError(f"Could not re-check the objects on {pretty}, try again")
        if isinstance(link, MoonrakerLink):
            script = "\n".join(f"EXCLUDE_OBJECT NAME={n}" for n in ids)
            sent, detail = link.gcode(script), script
        else:
            payload = {"print": {"command": "skip_objects", "obj_list": [int(i) for i in ids]}}
            sent, detail = link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
        if sent:
            SKIPPED.setdefault((alias, job), set()).update(ids)
            OBJECTS_CACHE.pop((alias, job), None)
        return sent, detail
    return run_direct("confirm_skip_objects", args, "skip_objects", None, ("RUNNING", "PAUSE"), send)


def tool_prepare_calibration(args):
    pid = printer_id(args)
    alias = args["printer"]
    items = args.get("items")
    if not isinstance(items, list) or not items or not all(i in CALIBRATION_BITS for i in items):
        raise ToolError("items deve essere un sottoinsieme non vuoto di bed_leveling, vibration, motor_noise")
    items = sorted(dict.fromkeys(items))
    option = sum(CALIBRATION_BITS[i] for i in items)
    with COMMAND_LOCK:
        direct_ready("prepare_calibration", alias, parked)
        summary = f"Calibrazione {', '.join(items)} su {alias}: gli assi si muovono e il piatto viene sondato."
        jpeg, photo = plate_shot(pid)
        return [image_content(jpeg)] + issue_token(alias, "calibration", {"items": items, "option": option}, summary, **photo)


def tool_confirm_calibration(args):
    def send(params):
        payload = {"print": {"command": "calibration", "option": params["option"]}}
        return link_of(args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("confirm_calibration", args, "calibration", None, parked, send,
                      after_sent=lambda alias: AXES.pop(alias, None))


def _unload_temp(raw):
    temp = (raw.get("temperatures") or {}).get("nozzle")
    return temp if isinstance(temp, (int, float)) and temp >= 180 else 210


def _active_fault(alias, code):
    fault = next((f for f in read_status(alias).get("hms_errors") or [] if f.get("full_code") == code), None)
    if fault is None:
        raise ToolError("La stampante non lo chiede più")
    return fault


def tool_prepare_answer(args):
    printer_id(args)
    alias, code, action = args["printer"], args.get("code"), args.get("action")
    if not is_bambu(alias):
        raise ToolError(f"{alias} è una stampante Klipper: nessun prompt Bambu a cui rispondere")
    with COMMAND_LOCK:
        direct_ready("prepare_answer", alias, None)
        fault = _active_fault(alias, code)
        offered = {a["id"]: a["label"] for a in answers_for(fault)}
        if type(action) is not int or action not in offered:
            raise ToolError(f"Risposta {action} non disponibile per {code}: usa uno degli id in attention[].answers")
        summary = f"Rispondere '{offered[action]}' al messaggio {code} su {alias}: {fault.get('description')}"
        return issue_token(alias, "answer", {"code": code, "action": action}, summary)


def tool_confirm_answer(args):
    def send(params):
        alias = args["printer"]
        fault = _active_fault(alias, params["code"])  # re-read: the prompt may have gone while the user thought
        if params["action"] not in {a["id"] for a in answers_for(fault)}:
            raise ToolError("La stampante non lo chiede più")
        link = link_of(alias)
        with link.lock:
            raw = dict(link.raw)
        payload = ANSWER_PAYLOADS[params["action"]](fault, raw)
        return link.publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("confirm_answer", args, "answer", None, None, send,
                      after_sent=lambda alias: AXES.pop(alias, None))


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


def tool_prepare_load_filament(args):
    printer_id(args)
    alias = args["printer"]
    with COMMAND_LOCK:
        raw = direct_ready("prepare_load_filament", alias, parked)
        if external_loaded(raw) is True:
            raise ToolError("filamento già caricato: prima scaricalo")
        summary = f"{AT_PRINTER}carico della bobina esterna su {alias}: l'ugello si scalda."
        return issue_token(alias, "load_filament", {}, summary)


def tool_confirm_load_filament(args):
    def send(_):
        return link_of(args["printer"]).publish(with_sequence(json.loads(json.dumps(LOAD_FILAMENT)))), json.dumps(LOAD_FILAMENT, ensure_ascii=False)
    return run_direct("confirm_load_filament", args, "load_filament", None, parked, send,
                      after_sent=lambda alias: AXES.pop(alias, None))


def tool_prepare_unload_filament(args):
    printer_id(args)
    alias = args["printer"]
    with COMMAND_LOCK:
        raw = direct_ready("prepare_unload_filament", alias, parked)
        if external_loaded(raw) is False:
            raise ToolError("nessun filamento caricato")
        temp = _unload_temp(raw)
        summary = f"{AT_PRINTER}scarico della bobina esterna su {alias}: l'ugello si scalda (temperatura decisa dalla stampante)."
        return issue_token(alias, "unload_filament", {"temp": temp}, summary)


def tool_confirm_unload_filament(args):
    def send(params):
        t = params["temp"]
        payload = {"print": {"command": "ams_change_filament", "ams_id": 255, "slot_id": 255,
                             "target": 255, "curr_temp": t, "tar_temp": t}}
        return link_of(args["printer"]).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return run_direct("confirm_unload_filament", args, "unload_filament", None, parked, send,
                      after_sent=lambda alias: AXES.pop(alias, None))


NOZZLE_DIAMETERS = (0.2, 0.4, 0.6, 0.8)
NOZZLE_TYPES = ("stainless_steel", "hardened_steel")
# Fallback when profiles/filaments.json is not deployed yet. id -> (name, type, min, max)
SPOOL_PROFILES = {
    "GFA00": ("Bambu PLA Basic", "PLA", 190, 230),
    "GFA01": ("Bambu PLA Matte", "PLA", 190, 230),
    "GFL99": ("Generic PLA", "PLA", 190, 230),
    "GFG99": ("Generic PETG", "PETG", 220, 260),
    "GFB99": ("Generic ABS", "ABS", 240, 270),
    "GFB98": ("Generic ASA", "ASA", 240, 270),
    "GFU99": ("Generic TPU", "TPU", 200, 250),
    # The other Generic profiles of Orca-Cad (codes from its printers/bambu_filament_ids.json, ranges from its @base profiles).
    "GFL96": ("Generic PLA Silk", "PLA", 190, 240),
    "GFL95": ("Generic PLA High Speed", "PLA", 190, 240),
    "GFL98": ("Generic PLA-CF", "PLA-CF", 190, 240),
    "GFG96": ("Generic PETG HF", "PETG", 220, 270),
    "GFG98": ("Generic PETG-CF", "PETG-CF", 240, 270),
    "GFG97": ("Generic PCTG", "PCTG", 240, 270),
    "GFN99": ("Generic PA", "PA", 240, 280),
    "GFN98": ("Generic PA-CF", "PA-CF", 260, 300),
    "GFN97": ("Generic PPA-CF", "PPA-CF", 280, 320),
    "GFN96": ("Generic PPA-GF", "PPA-GF", 280, 320),
    "GFC99": ("Generic PC", "PC", 260, 290),
    "GFS99": ("Generic PVA", "PVA", 190, 240),
    "GFS98": ("Generic HIPS", "HIPS", 220, 270),
    "GFS97": ("Generic BVOH", "BVOH", 190, 240),
    "GFR99": ("Generic EVA", "EVA", 175, 220),
    "GFR98": ("Generic PHA", "PHA", 190, 240),
    "GFP99": ("Generic PE", "PE", 175, 220),
    "GFP98": ("Generic PE-CF", "PE-CF", 175, 220),
    "GFP97": ("Generic PP", "PP", 220, 250),
    "GFP96": ("Generic PP-CF", "PP-CF", 220, 250),
    "GFP95": ("Generic PP-GF", "PP-GF", 220, 250),
    "GFT97": ("Generic PPS", "PPS", 300, 340),
    "GFT98": ("Generic PPS-CF", "PPS-CF", 310, 340),
    "GFU98": ("Generic TPU for AMS", "TPU", 200, 250),
    # Asked by Orca-Cad, 2026-11-11: the profiles its slicer can use.
    "GFL05": ("Overture Matte PLA", "PLA", 190, 230),
    "GFL04": ("Overture PLA", "PLA", 190, 230),
    "GFL01": ("PolyTerra PLA", "PLA", 190, 230),
    "GFL00": ("PolyLite PLA", "PLA", 190, 230),
    "GFL03": ("eSUN PLA+", "PLA", 190, 230),
    "GFG60": ("PolyLite PETG", "PETG", 220, 260),
    "GFB60": ("PolyLite ABS", "ABS", 240, 270),
    "GFB61": ("PolyLite ASA", "ASA", 240, 270),
}
VENDORS = {"PolyTerra": "Polymaker", "PolyLite": "Polymaker"}  # Product line -> vendor; otherwise the first word is the vendor.
# The full Orca catalog is generated on a Mac by tools/filament_catalog.py (Pygmy has no OrcaSlicer) and shipped as
# profiles/filaments.json. Without it the hand-written list above is used, so Pygmy keeps working.
_CATALOG = {}


def spool_catalog():
    path = CFG.get("profiles") or ""
    if path not in _CATALOG:
        entries = None
        if path:
            try:
                entries = json.loads((Path(path) / "filaments.json").read_text())["filaments"]
            except (OSError, ValueError, KeyError, TypeError):
                entries = None
        _CATALOG[path] = entries if isinstance(entries, list) and entries else [
            {"id": k, "name": v[0], "vendor": VENDORS.get(v[0].split()[0], v[0].split()[0]),
             "type": v[1], "min": v[2], "max": v[3], "models": "all"} for k, v in SPOOL_PROFILES.items()]
    return _CATALOG[path]


USER_SPOOL, USER_VENDOR = "user:", "My Orca profiles"


def user_spool_entries(alias):
    """The user's own Orca filament presets for a printer: its uploaded bundle plus the global Orca Cloud one."""
    try:
        own = json.loads(orca_file(alias).read_text()).get("filaments") or {}
    except (KeyError, OSError, ValueError, AttributeError):
        own = {}
    fils = {**load_cloud_bundle()["filaments"], **(own if isinstance(own, dict) else {})}  # the printer's own wins
    out = []
    for name in sorted(fils):
        flat = user_chain(name, fils)

        def temp(key, default):
            v = flat.get(key)
            try:
                return int(float(v[0] if isinstance(v, list) else v))
            except (TypeError, ValueError, IndexError):
                return default
        out.append({"id": USER_SPOOL + name, "name": name, "vendor": USER_VENDOR, "type": filament_type_of(flat) or "PLA",
                    "min": temp("nozzle_temperature_range_low", 190), "max": temp("nozzle_temperature_range_high", 230),
                    "models": "all"})
    return out


def studio_presets_path():
    """The user's Bambu Studio filament presets, by the id the printer reports (P...): one set for every printer."""
    return Path(os.environ["STATE_DIRECTORY"]) / "studio_filaments.json"


def studio_entries():
    try:
        entries = json.loads(studio_presets_path().read_text())
    except (KeyError, OSError, ValueError):
        return []
    return [e for e in entries.values() if isinstance(e, dict)] if isinstance(entries, dict) else []


def studio_preset(text):
    """One catalog entry from a Bambu Studio user filament preset (.json), or None when it is not one."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    fid, name = (data.get("filament_id"), data.get("name")) if isinstance(data, dict) else (None, None)
    if not isinstance(fid, str) or not fid or not isinstance(name, str) or not name:
        return None

    def first(key):
        v = data.get(key)
        return v[0] if isinstance(v, list) and v else v

    def temp(key, default):
        try:
            return int(float(first(key)))
        except (TypeError, ValueError):
            return default
    return {"id": fid, "name": name.split(" @")[0].strip(), "vendor": first("filament_vendor") or "Bambu Studio",
            "type": first("filament_type") or None, "min": temp("nozzle_temperature_range_low", 190),
            "max": temp("nozzle_temperature_range_high", 230), "models": "all"}


def tool_studio_presets(args):
    """Add the user's Bambu Studio filament presets (the .json files' text), so slots set from Studio get a name."""
    files = args.get("files")
    if not isinstance(files, list) or not files:
        raise ToolError("Choose your Bambu Studio filament preset files (.json)")
    found = [e for e in (studio_preset(t) for t in files[:500]) if e]
    if not found:
        raise ToolError("None of these files is a Bambu Studio filament preset: they have no filament_id. "
                        "Pick the .json files in Bambu Studio's user/<id>/filament/base folder")
    current = {e["id"]: e for e in studio_entries()}
    current.update({e["id"]: e for e in found})
    path = studio_presets_path()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(current))
    tmp.replace(path)
    return as_text({"added": len(found), "total": len(current), "skipped": len(files) - len(found)})


def spool_entries(alias):
    """Catalog entries a spool of this printer can be set to: the user's Orca filaments come first, on any printer,
    then the Bambu Studio presets the user added."""
    return user_spool_entries(alias) + studio_entries() + spool_catalog()


def name_slots(alias, slots):
    """Slots set by hand carry only a profile id: give them the name of that profile, if Pygmy knows it."""
    missing = [sl for sl in slots if isinstance(sl, dict) and not sl.get("name") and sl.get("profile_id")]
    if missing:
        names = {e["id"]: e["name"] for e in spool_entries(alias)}
        for sl in missing:
            sl["name"] = names.get(sl["profile_id"])


def catalog_name(profile_id):
    """The catalog name of a spool id (GFL04 -> Overture PLA): the slicer matches by name when its ids differ."""
    return next((e["name"] for e in spool_catalog() if e["id"] == profile_id), None) if profile_id else None


def spool_profiles(alias):
    """The filaments this printer can run: the ones for its slicer model plus the universal ("all") ones."""
    try:
        model = load_profile(alias).get("slicer_model")
    except ToolError:
        model = None
    return [{"id": e["id"], "name": e["name"], "material": e["type"], "vendor": e["vendor"], "min": e["min"], "max": e["max"]}
            for e in spool_entries(alias) if e.get("models") == "all" or model in (e.get("models") or [])]


# Orca's curr_bed_type names, so Orca-Cad slices for the plate on the bed. The A1 does not store it: Pygmy does.
PLATE_TYPES = ("Textured PEI Plate", "High Temp Plate", "Cool Plate", "Supertack Plate", "Engineering Plate", "Textured Cool Plate")
# Free model sites Orca-Cad can download from: the host decides the source.
SOURCE_URL = re.compile(r"https://(www\.)?(printables|thingiverse)\.com/[\w./?=&%#~+:-]{1,400}")
# A model sent from the phone; Orca-Cad fetches it from GET /requests/<id>/file.
MODEL_NAME = re.compile(r"[\w .()+-]{1,120}\.(stl|3mf|step|stp)", re.IGNORECASE)


def publish_send(alias, payload):
    def send(_):
        return link_of(alias).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return send


def pushall(alias):
    link_of(alias).publish(PUSHALL)


def tool_set_nozzle(args):
    diameter, kind = args.get("diameter"), args.get("type")
    if type(diameter) not in (int, float) or diameter not in NOZZLE_DIAMETERS:
        raise ToolError("diameter deve essere 0.2, 0.4, 0.6 o 0.8")
    if kind not in NOZZLE_TYPES:
        raise ToolError("type deve essere stainless_steel o hardened_steel")
    payload = {"system": {"command": "set_accessories", "accessory_type": "nozzle", "nozzle_diameter": diameter, "nozzle_type": kind}}
    return run_direct("set_nozzle", args, "set_nozzle", {"diameter": diameter, "type": kind}, parked,
                      publish_send(args.get("printer"), payload), after_sent=pushall)


def tool_set_spool(args):
    profile, color, slot = args.get("profile_id"), args.get("color"), args.get("slot")
    entry = next((e for e in spool_entries(args.get("printer")) if e["id"] == profile), None) if isinstance(profile, str) else None
    if entry is None:
        raise ToolError("profile_id non valido: usa uno di quelli offerti da printer_info")
    if not (isinstance(color, str) and re.fullmatch(r"[0-9A-F]{8}", color)):
        raise ToolError("color deve essere RRGGBBAA, esadecimale maiuscolo")
    material, low, high = entry["type"], entry["min"], entry["max"]
    # ponytail: without slot this is the external spool, ams_id 255 / tray_id 254 as Bambu Studio sends it (checked on the A1).
    # With a slot, ams_id is the AMS unit (A-D -> 0-3, HT1 -> 128) and tray_id the slot 0-3 (1-4).
    if slot is None:
        ams_id, tray_id = 255, 254
    else:
        index = slot_index(slot)
        if index == 254:
            raise ToolError("slot deve essere da A1 a D4 o da HT1 a HT9")
        ams_id, tray_id = index // 4, index % 4
    payload = {"print": {"command": "ams_filament_setting", "ams_id": ams_id, "tray_id": tray_id, "tray_info_idx": profile,
                         "setting_id": "", "tray_color": color, "tray_type": material,
                         "nozzle_temp_min": low, "nozzle_temp_max": high}}
    direct = {"profile_id": profile, "color": color}
    if slot is not None:
        direct["slot"] = slot
    if slot is None and isinstance(LINKS.get(args.get("printer")), MoonrakerLink):
        # Klipper has no tray to write: Pygmy keeps the external spool for status, slicing and the app.
        with DB:
            DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'spool', ?)",
                       (args["printer"], json.dumps({"profile_id": profile, "color": color,
                                                     "material": material, "name": entry["name"]})))
        return as_text({"printer": args["printer"], "action": "set_spool", "outcome": "sent",
                        "detail": f"bobina esterna: {material} {color}"})
    # An AMS slot only stores what is in it, like Bambu Studio does mid-print; the external spool keeps the parked rule.
    return run_direct("set_spool", args, "set_spool", direct, None if slot else parked,
                      publish_send(args.get("printer"), payload), after_sent=pushall)


PRINTING = ("RUNNING", "PREPARE", "PAUSE")


def tool_read_filament(args):
    """Ask the AMS to read a slot's RFID tag again (it turns the spool), as Bambu Studio's refresh does."""
    printer_id(args)
    slot = args.get("slot")
    index = slot_index(slot) if isinstance(slot, str) else 254
    if index == 254:
        raise ToolError("slot deve essere da A1 a D4 o da HT1 a HT9")
    unit, tray = index // 4, index % 4
    raw = read_status(args["printer"])
    now = raw.get("tray_now")
    try:
        now = int(now)
    except (TypeError, ValueError):
        now = 255
    # the user: never while this AMS feeds the print (254/255 = external spool / none).
    if raw.get("state") in PRINTING and now < 254 and (now // 4 == unit or (unit >= 128 and now == unit)):
        raise ToolError(f"AMS {onboard.unit_letter(unit)} sta alimentando la stampa: rileggi a stampa finita")
    payload = {"print": {"command": "ams_get_rfid", "ams_id": unit, "slot_id": tray}}
    return run_direct("read_filament", args, "read_filament", {"slot": slot}, None,
                      publish_send(args.get("printer"), payload), after_sent=pushall)


DRY_MODELS = {"AMS 2 Pro": 65, "AMS HT": 85}  # AMS units with a heater: model -> hottest drying temperature


def ams_unit_of(raw, unit):
    """(report id, unit dict) for an A-D letter, an HT name ('HT', 'HT2') or the id the printer reports, or None."""
    for u in raw.get("ams") or []:
        try:
            uid = int(u.get("id"))
        except (TypeError, ValueError):
            continue
        if isinstance(unit, int) and unit == uid:
            return uid, u
        if isinstance(unit, str):
            if unit.isdigit() and int(unit) == uid:
                return uid, u
            if unit.upper() == onboard.unit_letter(uid):
                return uid, u
    return None


def tool_ams_dry(args):
    """Start or stop drying on an AMS 2 Pro / AMS HT unit, as Bambu Studio sends it."""
    printer_id(args)
    printer, action = args["printer"], args.get("action")
    if action not in ("start", "stop"):
        raise ToolError("action must be start or stop")
    raw = read_status(printer)
    found = ams_unit_of(raw, args.get("unit"))
    if found is None:
        raise ToolError("No such AMS on this printer")
    uid, unit = found
    model = unit.get("model")
    if model not in DRY_MODELS:
        feeder = next((a for a in accessories_load() if a["kind"] == "dryer" and a["printer"] == printer
                       and a.get("ams") == onboard.unit_letter(uid)), None)
        if feeder:
            raise ToolError(f"This AMS has no heater: its dryer {feeder['name']} can be started from the app")
        raise ToolError("This AMS has no heater")
    if not onboard.ams_drying(model_code(printer)):
        raise ToolError("This printer cannot start AMS drying: use the button on the AMS")
    if action == "start" and raw.get("state") in ("RUNNING", "PAUSE"):
        raise ToolError("Drying is not available during a print")
    temp, hours = args.get("temp"), args.get("hours")
    if action == "start":
        if type(temp) is not int or not 45 <= temp <= DRY_MODELS[model]:
            raise ToolError(f"Drying temperature must be between 45 and {DRY_MODELS[model]} °C")
        if type(hours) is not int or not 1 <= hours <= 24:
            raise ToolError("Drying time must be 1 to 24 hours")
        payload_temp, cooling, duration, mode = temp, 45, hours, 1
    else:
        payload_temp, cooling, duration, mode = 0, 40, 0, 0
    payload = {"print": {"command": "ams_filament_drying", "sequence_id": "0", "ams_id": uid,
                         "temp": payload_temp, "cooling_temp": cooling, "duration": duration, "humidity": 0,
                         "mode": mode, "rotate_tray": False, "filament": "", "close_power_conflict": False}}
    letter = onboard.unit_letter(uid)
    detail = f" unit {letter} {temp}°C {hours}h" if action == "start" else f" unit {letter}"
    print(f"{printer}: drying {action}{detail}", file=sys.stderr, flush=True)
    run_direct("ams_dry", args, "ams_dry", {"unit": args.get("unit"), "action": action, "temp": temp, "hours": hours},
               None, publish_send(printer, payload), after_sent=pushall)
    return as_text({"sent": True})


def plate_type(alias):
    row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='plate_type'", (alias,)).fetchone()
    return row[0] if row else None


def tool_set_plate(args):
    printer_id(args)
    plate = args.get("plate")
    if plate not in PLATE_TYPES:
        raise ToolError("plate deve essere uno di " + ", ".join(PLATE_TYPES))
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'plate_type', ?)", (args["printer"], plate))
    return as_text({"printer": args["printer"], "plate_type": plate, "outcome": "saved"})


def tool_ready_files(args):
    printer_id(args)
    rows = DB.execute("SELECT file_id, name, model, nozzle, filament, time_s, weight_g, plate FROM uploads ORDER BY file_id DESC").fetchall()
    keys = ("file_id", "name", "model", "nozzle", "filament", "time_s", "weight_g", "plate")
    return as_text({"files": [dict(zip(keys, row)) for row in rows if library.exists(row[0])]})


def queued_file_ids():
    if DB is None:
        return set()
    return {r[0] for r in DB.execute("SELECT DISTINCT file_id FROM queue").fetchall()}


def pop_queued(alias, file_id):
    """A print starting from the queue drops its oldest entry; the file stays."""
    with DB:
        row = DB.execute("SELECT id FROM queue WHERE printer=? AND file_id=? ORDER BY id", (alias, file_id)).fetchone()
        if row:
            DB.execute("DELETE FROM queue WHERE id=?", (row[0],))


def tool_queue_add(args):
    printer_id(args)
    file_id = args.get("file_id")
    own = args.get("own", False)
    if type(file_id) is not int:
        raise ToolError("file_id must be an integer")
    if type(own) is not bool:
        raise ToolError("own must be true or false")
    if DB.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None or not library.exists(file_id):
        raise ToolError("File not found")
    with DB:
        cur = DB.execute("INSERT INTO queue (printer, file_id, own, created) VALUES (?,?,?,?)",
                         (args["printer"], file_id, 1 if own else 0, time.time()))
    return as_text({"id": cur.lastrowid})


def tool_queue_remove(args):
    printer_id(args)
    qid = args.get("id")
    if type(qid) is not int:
        raise ToolError("id must be an integer")
    with DB:
        row = DB.execute("SELECT file_id, own FROM queue WHERE id=? AND printer=?", (qid, args["printer"])).fetchone()
        # The DELETE decides: of two devices removing the same entry only one deletes a row.
        if row is None or not DB.execute("DELETE FROM queue WHERE id=?", (qid,)).rowcount:
            raise ToolError("Already removed")
        file_id, own = row
        left = DB.execute("SELECT COUNT(*) FROM queue WHERE file_id=?", (file_id,)).fetchone()[0]
    if own and left == 0:
        with DB:
            DB.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))
        library.remove(file_id)
    return as_text({"removed": qid})


def tool_queue_list(args):
    printer_id(args)
    rows = DB.execute(
        "SELECT q.id, q.file_id, u.name, u.time_s, u.weight_g, u.filament, u.plate, q.created "
        "FROM queue q JOIN uploads u ON u.file_id=q.file_id "
        "WHERE q.printer=? ORDER BY q.id", (args["printer"],)).fetchall()
    keys = ("id", "file_id", "name", "time_s", "weight_g", "filament", "plate", "created")
    jobs = [dict(zip(keys, row)) for row in rows if library.exists(row[1])]
    gone = [row[0] for row in rows if not library.exists(row[1])]
    if gone:  # a file removed outside Pygmy: its entries go, so prune and the queue stay honest
        with DB:
            DB.execute(f"DELETE FROM queue WHERE id IN ({','.join('?' * len(gone))})", gone)
    return as_text({"jobs": jobs})


def tool_delete_file(args):
    printer_id(args)
    file_id = args.get("file_id")
    if type(file_id) is not int:
        raise ToolError("file_id must be an integer")
    with DB:
        if DB.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None:
            raise ToolError("File not found")
        DB.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))
        DB.execute("DELETE FROM queue WHERE file_id=?", (file_id,))
    library.remove(file_id)
    return as_text({"deleted": file_id})


def tool_rename_file(args):
    printer_id(args)
    file_id = args.get("file_id")
    raw = args.get("name")
    if type(file_id) is not int or type(raw) is not str:
        raise ToolError("file_id and name are required")
    name = raw.strip()
    if name.endswith(".gcode.3mf"):
        name = name[:-len(".gcode.3mf")]
    name = re.sub(r"\s+", "_", name)
    stored = name + ".gcode.3mf"
    if not re.fullmatch(r"[\w.-]{1,120}\.gcode\.3mf", stored):
        raise ToolError("Use letters, numbers, . _ -")
    with DB:
        if DB.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None:
            raise ToolError("File not found")
        DB.execute("UPDATE uploads SET name=? WHERE file_id=?", (stored, file_id))
    return as_text({"file_id": file_id, "name": stored})


# Where a request may come from for each new status. Orca-Cad sets working/ready/failed, the app sets started.
# blocked = Orca-Cad waits for the user; its note (English, shown in the app) says what to do.
REQUEST_MOVES = {"working": ("pending", "blocked"), "blocked": ("pending", "working", "blocked"),
                 "ready": ("pending", "working", "blocked"), "failed": ("pending", "working", "blocked"),
                 "done": ("pending", "working", "blocked"), "started": ("ready",), "draft": ("working", "blocked")}
# draft = model fetched, waiting for the app's slice_request; draft -> pending happens only there.
OPEN_REQUESTS = ("pending", "working", "blocked", "ready", "failed", "draft")


def wake_orca(request_id):
    """Tell Orca-Cad the queue changed. Best effort: Orca-Cad also reads the queue when it starts."""
    url = CFG.get("orca_wake_url")
    if not url:
        return None

    def send():
        req = urllib.request.Request(url, data=json.dumps({"request_id": request_id}).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + CFG.get("orca_wake_token", "")})
        try:
            urllib.request.urlopen(req, timeout=5).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread


def tool_cancel_request(args):
    printer_id(args)
    rid = args.get("request_id")
    if type(rid) is not int:
        raise ToolError("request_id deve essere un intero")
    marks = ",".join("?" * len(OPEN_REQUESTS))
    engine = "orca"
    with DB:
        n = DB.execute(f"UPDATE print_requests SET status='cancelled' WHERE id=? AND printer=? AND status IN ({marks})",
                       (rid, args["printer"], *OPEN_REQUESTS)).rowcount
        if n:
            engine = DB.execute("SELECT COALESCE(engine, 'orca') FROM print_requests WHERE id=? AND printer=?",
                                (rid, args["printer"])).fetchone()[0]
    if not n:
        raise ToolError("Richiesta non trovata o gia' chiusa")
    if engine == "orca":
        wake_orca(rid)
    else:
        SLICE_WAKE.set()
    return as_text({"request_id": rid, "outcome": "cancelled"})


def request_engine(args):
    """engine: "server" by default only with a slot and the slicer up, else "orca"."""
    engine = args.get("engine") or ("server" if args.get("slot") and slicer.available() else "orca")
    if engine not in ("server", "orca"):
        raise ToolError("engine deve essere server o orca")
    return engine


def tool_request_print(args):
    printer_id(args)
    url = args.get("url")
    match = SOURCE_URL.fullmatch(url) if isinstance(url, str) else None
    if not match:
        raise ToolError("Serve un link https://printables.com o thingiverse.com")
    copies = args.get("copies", 1)
    draft = args.get("draft") is True  # fetch only; the app's slice_request picks spools and slices
    engine = "server" if draft else request_engine(args)
    if type(copies) is not int or not 1 <= copies <= 20:
        raise ToolError("copies: da 1 a 20")
    choices, slot = args.get("choices"), args.get("slot")
    if choices is not None and not isinstance(choices, dict):
        raise ToolError("choices deve essere un oggetto")
    if engine == "server" and not draft:
        raw = read_status(args["printer"])
        slot_filament(args["printer"], raw, slot)
    with DB:
        cur = DB.execute("INSERT INTO print_requests (printer, url, created, status, source, copies, engine, choices, "
                         "slot, stage) VALUES (?,?,?,'pending',?,?,?,?,?,?)",
                         (args["printer"], url, time.time(), match[2], copies, engine,
                          json.dumps(choices) if choices is not None else None, slot, "fetch" if draft else None))
    rid = cur.lastrowid
    if draft:
        SLICE_WAKE.set()
        return as_text({"request_id": rid, "printer": args["printer"], "url": url, "outcome": "fetching"})
    if engine == "orca":
        woke = wake_orca(rid) is not None
        return as_text({"request_id": rid, "printer": args["printer"], "url": url, "copies": copies,
                        "engine": engine, "outcome": "queued for Orca-Cad", "orca_cad_woken": woke})
    SLICE_WAKE.set()
    return as_text({"request_id": rid, "printer": args["printer"], "url": url, "copies": copies,
                    "engine": engine, "outcome": "queued for slicing"})


def store_model(rid, data):
    """Keep the model bytes of request rid (inside a DB transaction); bytes of closed requests go."""
    marks = ",".join("?" * len(OPEN_REQUESTS))
    DB.execute("DELETE FROM models WHERE request_id=?", (rid,))
    DB.execute("INSERT INTO models (request_id, data) VALUES (?,?)", (rid, data))
    DB.execute(f"DELETE FROM models WHERE request_id NOT IN (SELECT id FROM print_requests WHERE status IN ({marks}))",
               OPEN_REQUESTS)


def plates_note(facts):
    return f"This project has {facts['plates']} plates. Open it on the desktop." if facts["plates"] > 1 else None


def upload_model(alias, name, data, engine=None, choices=None, slot=None, draft=False):
    """A model file from the phone becomes a request; sliced on the server or by Orca-Cad.
    draft: stop at status draft with the model's facts; the app slices later with slice_request."""
    printer_id({"printer": alias})
    if not MODEL_NAME.fullmatch(name):
        raise ToolError("Formato non ammesso: serve un file STL, 3MF o STEP")
    if name.lower().endswith(".gcode.3mf"):  # already sliced: it belongs to Files, never to the slicer
        raise ToolError("This file is already sliced: it goes to Files, not to Print now.")
    if draft:
        facts = slicer.model_facts(name, data)  # several plates: the app asks which one
        with DB:
            cur = DB.execute("INSERT INTO print_requests (printer, url, created, status, source, file_name, file_size, "
                             "engine, facts) VALUES (?,'',?,'draft','upload',?,?,'server',?)",
                             (alias, time.time(), name, len(data), json.dumps(facts)))
            store_model(cur.lastrowid, data)
        return {"id": cur.lastrowid, "facts": facts}
    engine = engine or ("server" if slot and slicer.available() else "orca")
    if engine not in ("server", "orca"):
        raise ToolError("engine deve essere server o orca")
    if choices is not None and not isinstance(choices, dict):
        raise ToolError("choices deve essere un oggetto")
    if engine == "server":
        raw = read_status(alias)
        slot_filament(alias, raw, slot)
    marks = ",".join("?" * len(OPEN_REQUESTS))
    with DB:
        cur = DB.execute("INSERT INTO print_requests (printer, url, created, status, source, file_name, file_size, "
                         "engine, choices, slot) VALUES (?,'',?,'pending','upload',?,?,?,?,?)",
                         (alias, time.time(), name, len(data), engine,
                          json.dumps(choices) if choices is not None else None, slot))
        DB.execute("INSERT INTO models (request_id, data) VALUES (?,?)", (cur.lastrowid, data))
        # Keep the bytes only while their request is open.
        DB.execute(f"DELETE FROM models WHERE request_id NOT IN (SELECT id FROM print_requests WHERE status IN ({marks}))",
                   OPEN_REQUESTS)
    rid = cur.lastrowid
    if engine == "orca":
        woke = wake_orca(rid) is not None
        return {"request_id": rid, "file_name": name, "file_size": len(data), "engine": engine,
                "outcome": "queued for Orca-Cad", "orca_cad_woken": woke}
    SLICE_WAKE.set()
    return {"request_id": rid, "file_name": name, "file_size": len(data), "engine": engine,
            "outcome": "queued for slicing"}


def tool_reply_request(args):
    """the user answers a blocked request (e.g. a code or a choice it needs): it goes back to pending with the reply."""
    printer_id(args)
    rid, text = args.get("request_id"), args.get("reply")
    if type(rid) is not int or not (isinstance(text, str) and 0 < len(text.strip()) <= 300):
        raise ToolError("Serve request_id intero e una risposta di massimo 300 caratteri")
    engine = "orca"
    with DB:
        n = DB.execute("UPDATE print_requests SET status='pending', reply=? WHERE id=? AND printer=? AND status='blocked'",
                       (text.strip(), rid, args["printer"])).rowcount
        if n:
            engine = DB.execute("SELECT COALESCE(engine, 'orca') FROM print_requests WHERE id=? AND printer=?",
                                (rid, args["printer"])).fetchone()[0]
    if not n:
        raise ToolError("Richiesta non trovata o non in attesa di risposta")
    if engine == "orca":
        wake_orca(rid)
    else:
        SLICE_WAKE.set()
    return as_text({"request_id": rid, "outcome": "reply sent to Orca-Cad"})


def tool_slice_request(args):
    """The app's step 4: a draft gets its printer, one spool per model colour and settings, then slices.
    A sliced job not started yet (ready) can be sliced again with other files, copies or settings."""
    printer_id(args)
    printer, rid = args["printer"], args.get("id")
    slots, choices, copies = args.get("slots"), args.get("choices") or {}, args.get("copies", 1)
    if type(rid) is not int:
        raise ToolError("This job is not waiting for slicing")
    row = DB.execute("SELECT facts FROM print_requests WHERE id=? AND status IN ('draft', 'ready')", (rid,)).fetchone()
    if row is None:
        raise ToolError("This job is not waiting for slicing")
    facts = json.loads(row[0]) if row[0] else {}
    colors = facts.get("colors") or []
    plate_no = args.get("plate_no")
    if facts.get("plates", 1) > 1:  # multi-plate project: the app's plate picker says which one (the user 2026-11-15)
        known = [p.get("n") for p in facts.get("plate_info") or []] or list(range(1, facts["plates"] + 1))
        if type(plate_no) is not int or plate_no not in known:
            raise ToolError("Pick a plate to print")
    if not (isinstance(slots, list) and len(slots) == max(1, len(colors)) and all(isinstance(s, str) for s in slots)):
        raise ToolError("Pick one spool per colour")
    if not isinstance(choices, dict):
        raise ToolError("Could not read the print settings")
    files = None
    if facts.get("files"):  # a bundle: which meshes to slice (missing = all of them)
        picked = choices.get("files")
        if picked is None:
            picked = list(range(len(facts["files"])))
        if (not isinstance(picked, list) or not picked
                or not all(type(i) is int and 0 <= i < len(facts["files"]) for i in picked)
                or len(set(picked)) != len(picked)):
            raise ToolError("Pick at least one file")
        files = picked
    if type(copies) is not int or not 1 <= copies <= 20:
        raise ToolError("Copies: from 1 to 20")
    raw = read_status(printer)
    for slot in set(slots) if not isinstance(link_of(printer), MoonrakerLink) else ():  # one spool may serve several colours
        slot_filament(printer, raw, slot)
    if args.get("standard") is True:  # Standard drops the custom settings, not Re-orient or "fresh"
        choices = {k: True for k in ("reorient", "fresh") if choices.get(k) is True}
    if files is None:
        choices.pop("files", None)
    else:
        choices["files"] = files
    choices.pop("plate_no", None)
    if facts.get("plates", 1) > 1:
        choices["plate_no"] = plate_no
    with DB:
        n = DB.execute("UPDATE print_requests SET status='pending', stage='slice', printer=?, slots=?, choices=?, "
                       "copies=?, file_id=NULL, plates=NULL WHERE id=? AND status IN ('draft', 'ready')",
                       (printer, json.dumps(slots), json.dumps(choices), copies, rid)).rowcount
    if not n:
        raise ToolError("This job is not waiting for slicing")
    SLICE_WAKE.set()
    return as_text({"request_id": rid, "printer": printer, "outcome": "queued for slicing"})


def update_request_status(rid, printer, status, note, plates):
    """Move a request to `status`; plates is the ordered file_id list (or None). Returns rowcount."""
    prev = REQUEST_MOVES[status]
    with DB:
        return DB.execute(f"UPDATE print_requests SET status=?, note=?, file_id=COALESCE(?, file_id), "
                          f"plates=COALESCE(?, plates), next_plate=COALESCE(?, next_plate) "
                          f"WHERE id=? AND printer=? AND status IN ({','.join('?' * len(prev))})",
                          (status, note, plates[0] if plates else None, json.dumps(plates) if plates else None,
                           0 if plates else None, rid, printer, *prev)).rowcount


def _plate_stem(file_name):
    r"""Sanitized file stem for plate names: [\w.-], at most 100 chars, fallback "model"."""
    return re.sub(r"[^\w.-]", "", Path(file_name or "").stem)[:100] or "model"


def _nozzle_diameter(raw):
    return (raw.get("nozzles") or [{}])[0].get("nozzle_diameter")


def _other_machines(printer):
    """Machine preset -> alias for every other printer, so a too-big reply can say where it fits."""
    out = {}
    for alias in CFG.get("printers", {}):
        if alias == printer:
            continue
        try:
            profile = load_profile(alias)
            try:
                nozzle = _nozzle_diameter(read_status(alias))
            except Exception:
                nozzle = None
            out[slicer.machine_preset(profile.get("model"), nozzle)] = alias
        except Exception:
            continue
    return out


def _fetch_link(rid, source):
    """(name, data, others) of a link request; errors bubble up (-> failed)."""
    url = DB.execute("SELECT url FROM print_requests WHERE id=?", (rid,)).fetchone()[0]
    if source in ("printables", "thingiverse"):
        return (*fetch.fetch_model(url), None)  # (name, data, others, profile)
    raise ToolError("Links are not supported yet")


def _fetch_request(rid, source):
    """stage='fetch': download the model, keep it, stop at draft with its facts. Never slices."""
    name, data, others, profile = _fetch_link(rid, source)
    facts = slicer.model_facts(name, data)  # several plates: the app asks which one
    if name.endswith(fetch.BUNDLE_EXT):  # several meshes from one page: the app asks which files
        facts["files"] = fetch.bundle_names(data)
    if profile:
        facts["profile"] = profile  # the model's print profile, shown in step 1
    note = ("Also on this page: " + ", ".join(others))[:300] if others else None
    with DB:
        if DB.execute("UPDATE print_requests SET status='draft', facts=?, file_name=?, file_size=?, note=? "
                      "WHERE id=? AND status='working'",
                      (json.dumps(facts), name, len(data), note, rid)).rowcount:
            store_model(rid, data)


def klipper_filaments(alias, raw, slots):
    """Klipper has no filament ids: the ACE slot picked (A1..A4), else the spool set in the app, else PLA."""
    trays = {t["slot"]: t for t in onboard.ams_trays(raw.get("ams"))}
    stored = stored_spool(alias)
    filaments = []
    for slot in slots:
        ace = (trays.get(slot) or {}).get("material")
        filaments.append({"filament_id": None if ace else stored.get("profile_id"),
                          "filament_type": ace or stored.get("material") or "PLA",
                          "filament_name": None if ace else catalog_name(stored.get("profile_id"))})
    return filaments


def _slice_request(rid, printer, source, file_name, choices_json, slots, copies, stage=None):
    raw = read_status(printer)
    klipper = isinstance(link_of(printer), MoonrakerLink)
    # No AMS (same test as printer_info's ams_present): every colour prints on the one loaded spool.
    if klipper:
        filaments = klipper_filaments(printer, raw, slots)
        feed = [254] * len(slots)
    else:
        if raw.get("ams"):
            spools = [slot_filament(printer, raw, slot) for slot in slots]
        else:
            spools = [slot_filament(printer, raw, slots[0])] * len(slots)
        filaments = [{"filament_id": s.get("profile_id"), "filament_type": s.get("material"),
                      "filament_name": catalog_name(s.get("profile_id"))} for s in spools]
        feed = [slot_index(s) for s in slots] if raw.get("ams") else [254] * len(slots)
    if source == "upload" or stage == "slice":  # a draft already holds its model
        m = DB.execute("SELECT data FROM models WHERE request_id=?", (rid,)).fetchone()
        if m is None:
            raise ToolError("Could not slice this model")
        name, data, others = file_name, m[0], ()
    else:
        name, data, others, _ = _fetch_link(rid, source)
    profile = load_profile(printer)
    machine = slicer.machine_preset(profile.get("model"), cfg_nozzle(printer) or _nozzle_diameter(raw))
    user = user_presets_for(printer, filaments)  # every printer: filaments and processes, machine stays the printer's
    if user and user.get("parent"):  # a bundle uploaded for this printer brings its own machine preset
        machine = user.pop("parent")
    choices = json.loads(choices_json) if choices_json else {}
    apply_default_process(printer, user, choices)
    process = choices.get("process")
    if process is not None and (not isinstance(process, str) or not user or process not in user["processes"]):
        choices.pop("process")  # a process profile that is not the user's is not a user choice
    if user and not (user.get("machine") or choices.get("process")
                     or any((f.get("filament_id") or "").startswith(USER_SPOOL) for f in filaments)):
        user = None  # none of the user's presets is in play: slice with the built-in ones
    if name.endswith(fetch.BUNDLE_EXT) and choices.get("files") is not None:
        name, data = fetch.bundle_pick(data, choices["files"])  # the meshes picked in step 1
    if "plate" not in choices and (mounted := plate_type(printer)):  # Klipper too (E3K, 2026-11-17)
        choices["plate"] = mounted  # Orca falls back to Cool Plate, which refuses PLA
    machines = _other_machines(printer)
    try:
        plates = slicer.slice(data, name, machine, filaments,
                              choices, bool(choices.get("reorient")), copies or 1,
                              other_machines=list(machines),
                              machine_overrides=None if user and user.get("machine") else cfg_machine_of(printer),
                              user_presets=user)
    except slicer.SliceError as exc:
        exc.other_machines = machines  # preset -> alias, for the "Fits on" note
        raise
    file_ids = []
    stem = _plate_stem(name)
    colors = [] if klipper else [s.get("color") for s in spools]  # headless Orca draws no plate image: Pygmy does, in the spools' colours
    for i, plate in enumerate(plates):
        plate_name = f"{stem}_{i + 1}.gcode.3mf" if len(plates) > 1 else f"{stem}.gcode.3mf"
        file_ids.append(upload_file(plate_name, preview.with_previews(plate["gcode_3mf"], colors))["file_id"])
        # The spools picked in step 2, one per model colour: the start sends exactly these.
        DB.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps(feed), file_ids[-1]))
    note = ("Also on this page: " + ", ".join(others))[:300] if others else None
    if not update_request_status(rid, printer, "ready", note, file_ids):
        # Cancelled while slicing: drop the files nobody will print.
        if file_ids:
            marks = ",".join("?" * len(file_ids))
            with DB:
                DB.execute(f"DELETE FROM uploads WHERE file_id IN ({marks})", file_ids)
            for fid in file_ids:
                library.remove(fid)
        raise ToolError("Could not slice this model")


def slice_once():
    """Slice the oldest pending server-engine request: pending -> working -> ready/failed. True if one ran."""
    row = DB.execute("SELECT id, printer, source, file_name, choices, slot, copies, stage, slots FROM print_requests "
                     "WHERE status='pending' AND engine='server' ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return False
    rid, printer, source, file_name, choices_json, slot, copies, stage, slots = row
    if not DB.execute("UPDATE print_requests SET status='working' WHERE id=? AND status='pending'", (rid,)).rowcount:
        return True
    try:
        if stage == "fetch":
            _fetch_request(rid, source)
            return True
        if slots:
            slots = json.loads(slots)
        else:
            slots = [slot]
        _slice_request(rid, printer, source, file_name, choices_json, slots, copies, stage)
    except Exception as err:  # never the secret: note and log carry no URL or token
        note = "Could not slice this model"
        if isinstance(err, (ToolError, slicer.SliceError, fetch.FetchError)):
            note = str(err) or note
        if isinstance(err, slicer.SliceError) and err.fits_on:
            try:
                names, _ = app_names_models()
            except Exception:
                names = {}
            machines = getattr(err, "other_machines", {})
            note = (note + ". Fits on: " + ", ".join(
                names.get(machines.get(m, m), machines.get(m, m)) for m in err.fits_on))[:300]
        traceback.print_exc()
        print(f"slice {rid}: {note}", file=sys.stderr, flush=True)
        with DB:
            DB.execute("UPDATE print_requests SET status='failed', note=? WHERE id=? AND status='working'", (note, rid))
    return True


def reset_stuck_slices():
    """Requests left 'working' by a restart go back to pending, or nothing slices them again."""
    with DB:
        DB.execute("UPDATE print_requests SET status='pending' WHERE status='working' AND engine='server'")


def slice_worker():
    reset_stuck_slices()
    while True:
        try:
            while slice_once():
                pass
        except Exception as err:
            print(f"slice worker: {err}", file=sys.stderr, flush=True)
        SLICE_WAKE.wait(10)
        SLICE_WAKE.clear()


def tool_print_requests(args):
    printer_id(args)
    printer = args["printer"]
    if args.get("done") is not None:  # Older Orca-Cad call: done=<id>.
        args = {**args, "id": args["done"], "status": "done"}
    status = args.get("status")
    if status is not None:
        rid, note = args.get("id"), args.get("note")
        if type(rid) is not int or status not in REQUEST_MOVES:
            raise ToolError("Serve id intero e status tra " + ", ".join(REQUEST_MOVES))
        if note is not None and not (isinstance(note, str) and len(note) <= 300):
            raise ToolError("note: testo di massimo 300 caratteri")
        plates = None
        if status == "ready":  # One file per plate, in print order.
            plates = args.get("file_ids", [args["file_id"]] if args.get("file_id") is not None else None)
            if not (isinstance(plates, list) and 1 <= len(plates) <= 20 and all(type(f) is int for f in plates)
                    and all(DB.execute("SELECT 1 FROM uploads WHERE file_id=?", (f,)).fetchone() for f in plates)):
                raise ToolError("ready richiede file_id o file_ids: da 1 a 20 file caricati su Pygmy, in ordine di piatto")
        if status == "started":  # Multi-plate request: the next plate becomes the one on offer.
            row = DB.execute("SELECT plates, next_plate FROM print_requests WHERE id=? AND printer=? AND status='ready'",
                             (rid, printer)).fetchone()
            order = json.loads(row[0]) if row and row[0] else []
            if row and row[1] + 1 < len(order):
                with DB:
                    DB.execute("UPDATE print_requests SET next_plate=?, file_id=? WHERE id=?", (row[1] + 1, order[row[1] + 1], rid))
                status = None
    if status is not None:
        n = update_request_status(rid, printer, status, note, plates)
        if not n:
            row = DB.execute("SELECT status FROM print_requests WHERE id=? AND printer=?", (rid, printer)).fetchone()
            if row is None:
                raise ToolError("Richiesta non trovata")
            if row[0] == "cancelled":
                raise ToolError("Richiesta annullata dall'utente: fermati e non caricare nulla")
            raise ToolError(f"Richiesta in stato {row[0]}, non puo' passare a {status}")
    marks = ",".join("?" * len(OPEN_REQUESTS))
    keys = ("id", "printer", "url", "created", "status", "file_id", "note", "plates", "plate_index",
            "source", "file_name", "file_size", "reply", "copies", "facts")
    rows = DB.execute("SELECT id, printer, url, created, status, file_id, note, plates, COALESCE(next_plate, 0), "
                      "COALESCE(source, 'link'), file_name, file_size, reply, COALESCE(copies, 1), facts "
                      f"FROM print_requests WHERE printer=? AND status IN ({marks}) ORDER BY id", (printer, *OPEN_REQUESTS)).fetchall()
    out = [dict(zip(keys, row)) for row in rows]
    for r in out:
        r["plates"] = json.loads(r["plates"]) if r["plates"] else ([r["file_id"]] if r["file_id"] is not None else [])
        facts = r.pop("facts")
        if r["status"] == "draft":
            r["facts"] = json.loads(facts) if facts else {"plates": 1, "colors": []}
    return as_text({"requests": out})


def tool_prepare_gcode(args):
    pid = printer_id(args)
    alias = args["printer"]
    gcode = args.get("gcode")
    if not isinstance(gcode, str) or not gcode.strip():
        raise ToolError("gcode deve essere una stringa non vuota")
    if len(gcode) > 2000:
        raise ToolError("gcode troppo lungo: massimo 2000 caratteri")
    with COMMAND_LOCK:
        direct_ready("prepare_gcode", alias, parked)
        summary = f"Invio del G-code grezzo a {alias}: '{gcode}'. Pygmy non controlla i limiti del G-code grezzo."
        jpeg, photo = plate_shot(pid)
        return [image_content(jpeg)] + issue_token(alias, "gcode", {"gcode": gcode}, summary, **photo)


def tool_confirm_gcode(args):
    def send(params):
        text = params["gcode"]
        return link_of(args["printer"]).gcode(text), text
    return run_direct("confirm_gcode", args, "gcode", None, parked, send,
                      after_sent=lambda alias: AXES.pop(alias, None))


def tool_recheck(args):
    printer_id(args)
    alias = args["printer"]
    with COMMAND_LOCK:
        result = settle_lock(alias)
        if result is None:
            return as_text({"printer": alias, "locked": False})
        return as_text({**result, "locked": False})


def schema(**extra):
    props = {"printer": {"type": "string", "description": "Alias della stampante, per esempio a1"}, **extra}
    return {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}


SKIP_SCHEMA = {"type": "object", "properties": {
    "printer": {"type": "string", "description": "Alias della stampante, per esempio a1"},
    "objects": {"type": "array", "items": {"type": "string"}, "description": "Id degli oggetti da saltare, come in print_objects"},
    "obj_ids": {"type": "array", "items": {"type": "integer"}, "description": "Solo Bambu, vecchio modo: id interi; meglio objects"}},
    "required": ["printer"], "additionalProperties": False}
KEY = {"idempotency_key": {"type": "string", "description": "Chiave nuova per ogni comando (8-128 caratteri); stessa chiave, stesso esito senza reinvio"}}
LIGHT_SWITCH = {"type": "object", "properties": {
    "printer": {"type": "string", "description": "Alias della stampante, per esempio a1"},
    "on": {"type": "boolean", "description": "true accende, false spegne"},
    "light": {"type": "string", "description": "Nome della luce da status.lights; ometti per tutte"}},
    "required": ["printer", "on"], "additionalProperties": False}
TOKEN = {"token": {"type": "string", "description": "confirm_token restituito dal prepare"}}
TEMP = {"heater": {"type": "string", "enum": ["nozzle", "bed", "chamber"]}, "target": {"type": "integer", "description": "Gradi Celsius, 0 spegne"}}
FILE_ID = {"file_id": {"type": "integer", "description": "file_id restituito dallo script pygmy-upload.sh"}}
SLOT = {"slot": {"type": "string", "description": "optional AMS slot to use, e.g. A2, B1, HT or external; default: the tray matching the file's material and nearest colour"}}
SLOTS = {"slots": {"type": "array", "items": {"type": "string"}, "description": "optional: one slot id per row of the sheet's feed (A1..D4, HT1.., external) to use instead of the slot it shows; omit to use the sheet's choice"}}
CONFIRM_RULE = " Mostra il riepilogo all'utente e chiama il confirm solo dopo il suo si' esplicito."
HOME_AXES = {"axes": {"type": "string", "enum": ["xy", "all"], "description": "xy = G28 X (Z fermo), all = G28 (Z tasta il piatto)"}}
HOME_AXES_KLIPPER = {"axes": {"type": "string", "enum": ["xy", "all"], "description": "xy = G28 X Y (Z fermo), all = G28 (Z tasta il piatto)"}}
MOVE_AXES = {axis: {"type": "number", "description": f"{axis.upper()} assoluta in mm, ometti per lasciarla ferma"} for axis in "xyz"}


def optional_props(required, **extra):
    result = schema(**extra)
    result["required"] = ["printer", *required]
    return result


def optional_axes(**extra):
    result = schema(**MOVE_AXES, **extra)
    result["required"] = ["printer", *extra]
    return result


TOOLS = {
    "status": (tool_status, "Stato attuale della stampante: progresso, temperature, errori HMS. attention elenca i messaggi attivi: handling persona = serve un intervento manuale da chiedere all'utente; sicurezza = non rispondere mai da solo; notifica = solo informazione (es. scheda SD piena), non blocca la stampante.", schema(), False),
    "list_printers": (tool_list_printers, "Elenco delle stampanti gestite da Pygmy: alias, nome e modello. Nessun access code.", {"type": "object", "properties": {}, "required": []}, False),
    "orca_cloud": (tool_orca_cloud, "Account Orca Cloud, uno solo per tutte le stampanti: stato e accesso con Google, Apple, GitHub o email. Fornisce filamenti e processi; la macchina resta quella della stampante. Azioni: status, login, login_paste, login_done, logout.", {"type": "object", "properties": {"printer": {"type": "string", "description": "Ignorato: l'account e' globale"}, "action": {"type": "string", "enum": ["status", "login", "login_paste", "login_done", "logout"]}, "provider": {"type": "string", "enum": ["google", "apple", "github", "email"]}, "email": {"type": "string"}, "password": {"type": "string"}, "url": {"type": "string", "description": "Indirizzo incollato dall'utente dopo l'accesso nel browser"}}, "required": [], "additionalProperties": False}, True),
    "printer_info": (tool_printer_info, "Dati per lo slicing: modello, ugello, filamento caricato con grammi rimasti, stampanti disponibili, se e' libera. plate = piatto visto ora dalla camera: clear, occupied o unknown con il motivo. null = dato non noto, non indovinarlo. Con file_id la risposta ha anche fits: null = questa stampante e' adatta al file affettato (modello e ugello), altrimenti il motivo.", optional_props((), **FILE_ID), False),
    "camera_snapshot": (tool_camera_snapshot, "Foto della camera. Da usare solo se l'utente la chiede esplicitamente.", schema(), False),
    "plate_photo": (tool_plate_photo, "Foto del piatto per decidere se e' libero. Segui le regole nella risposta.", schema(), False),
    "hms_diagnose": (tool_hms_diagnose, "Errori HMS attivi con codice, modulo, gravita', descrizione, azioni possibili e handling (persona o sicurezza). Each error lists the tools that can answer it (resume, ignore, stop): use them only with the user's yes; ignore skips a warning the printer asks about.", schema(), False),
    "error_log": (tool_error_log, "Every printer error code Pygmy has seen, newest first (max 50): printer, code, description, first_seen, last_seen, count.", {"type": "object", "properties": {}, "required": []}, False),
    "plate_cleared": (tool_plate_cleared, "Segna il piatto come liberato dopo una stampa finita: solo quando the user lo dice o lo vede dalla foto.", schema(), True),
    "set_light": (tool_set_light, "Accende o spegne la luce della camera.", LIGHT_SWITCH, True),
    "pause": (simple_command("pause"), "Mette in pausa la stampa e verifica lo stato.", schema(**KEY), True),
    "resume": (simple_command("resume"), "Riprende una stampa in pausa e verifica lo stato.", schema(**KEY), True),
    "ignore": (tool_ignore, "Ignores the warning the print is paused on (e.g. build plate not detected) and lets the print continue, like Resume.", schema(**KEY), True),
    "prepare_stop": (tool_prepare_stop, "Prepara lo stop, irreversibile." + CONFIRM_RULE, schema(), True),
    "confirm_stop": (tool_confirm_stop, "Esegue lo stop preparato, dopo il si' dell'utente.", schema(**TOKEN, **KEY), True),
    "set_temperature": (tool_set_temperature, "Imposta una temperatura entro la soglia del profilo.", schema(**TEMP, **KEY), True),
    "prepare_temperature": (tool_prepare_temperature, "Prepara una temperatura sopra soglia." + CONFIRM_RULE, schema(**TEMP), True),
    "confirm_temperature": (tool_confirm_temperature, "Applica la temperatura preparata, dopo il si' dell'utente.", schema(**TOKEN, **KEY), True),
    "prepare_print_start": (tool_prepare_print_start, "Controlla stampante e file e scatta la foto del piatto. Mostra foto, photo_url e riepilogo completo, avvisi sulla bobina compresi, all'utente e chiama il confirm solo dopo il suo si' esplicito.", {**schema(**FILE_ID, **SLOT), "required": ["printer", "file_id"]}, True),
    "prepare_reprint": (tool_prepare_reprint, "Prepares printing a file again from the printer's own storage (or Pygmy's copy if it left the printer). Use a name from printer_files. Same answer and same confirm_print_start as prepare_print_start.", optional_props(("name",), name={"type": "string", "description": "File name as printer_files lists it"}), True),
    "confirm_print_start": (tool_confirm_print_start, "Avvia la stampa preparata, dopo il si' dell'utente sulla foto del piatto.", {**schema(**TOKEN, **KEY, **SLOTS), "required": ["printer", "token", "idempotency_key"]}, True),
    "prepare_home": (tool_prepare_home, "Prepara l'azzeramento assi con la foto del piatto: giudica la foto prima di confermare. Mai durante una stampa." + CONFIRM_RULE, schema(**HOME_AXES), True),
    "confirm_home": (tool_confirm_home, "Esegue l'azzeramento preparato." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "move": (tool_move, f"Sposta gli assi in mm assoluti, solo dopo azzeramento completo. Z scende libera solo nella posa sicura X-48 Y256, altrimenti prepare_move e confirm_move.", optional_axes(**KEY), True),
    "prepare_move": (tool_prepare_move, "Prepara un movimento assi con la foto del piatto, anche con discesa di Z." + CONFIRM_RULE, optional_axes(), True),
    "confirm_move": (tool_confirm_move, "Esegue il movimento preparato." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "jog": (tool_jog, "Movimento relativo in mm su una stampante Klipper, un asse alla volta, al massimo 100 mm. Solo con l'asse azzerato.", schema(axis={"type": "string", "enum": ["x", "y", "z"]}, distance={"type": "number", "description": "Millimetri, da -100 a 100: positivo avanti/su, negativo indietro/giu'"}, **KEY), True),
    "home": (tool_home, "Azzeramento diretto su una stampante Klipper, senza foto: 'G28 X Y' o 'G28'. Mai durante una stampa.", schema(**HOME_AXES_KLIPPER, **KEY), True),
    "motors_off": (tool_motors_off, "Rilascia i motori di una stampante Klipper (M84): la posizione va persa e serve un nuovo Home. Mai durante una stampa.", schema(**KEY), True),
    "recheck": (tool_recheck, "Rilegge lo stato dopo un esito sconosciuto e sblocca la stampante. Non reinvia nulla; un avvio rimasto in coda viene annullato.", schema(), True),
    "set_print_speed": (tool_set_print_speed, "Imposta la velocita' di stampa da 1 a 4. Solo durante una stampa o in pausa.", schema(level={"type": "integer", "description": "Velocita' 1-4"}, **KEY), True),
    "set_fan": (tool_set_fan, "Imposta la velocita' di una ventola da 0 a 100%.", schema(fan={"type": "string", "enum": ["part", "aux", "chamber"]}, percent={"type": "integer", "description": "0-100"}, **KEY), True),
    "set_detector": (tool_set_detector, "Attiva o disattiva un sensore xcam. Sensibilita' opzionale per l'arresto.", schema(module={"type": "string", "enum": list(DETECTOR_MODULES)}, enabled={"type": "boolean"}, sensitivity={"type": "string", "enum": list(SENSITIVITIES)}, **KEY), True),
    "set_print_option": (tool_set_print_option, "Attiva o disattiva un'opzione di stampa. Per pygmy_flow_cali indica mode: auto, on o off (calibrazione del flusso all'avvio).", optional_props(("option", "idempotency_key"), option={"type": "string", "description": f"{', '.join([*PRINT_OPTIONS, 'pygmy_spaghetti', 'pygmy_spaghetti_pause', 'pygmy_start_photo', 'pygmy_flow_cali', 'pygmy_default_process'])}, or filament_sensor:<name> on Klipper"}, enabled={"type": "boolean"}, process={"type": "string", "description": "Solo per pygmy_default_process: il profilo di stampa predefinito della stampante, vuoto = quello integrato"}, mode={"type": "string", "enum": list(FLOW_CALI_MODES), "description": "Solo per pygmy_flow_cali"}, **KEY), True),
    "clear_errors": (tool_clear_errors, "Pulisce gli errori mostrati dalla stampante.", schema(**KEY), True),
    "dismiss_spaghetti": (tool_dismiss_spaghetti, "Falso allarme spaghetti: niente avvisi fino alla fine di questa stampa. Solo su richiesta dell'utente.", schema(), True),
    "print_objects": (tool_print_objects, "Oggetti della stampa in corso: id, nome, posizione sul piatto, se gia' saltati, con la foto del piatto. Da usare prima di prepare_skip_objects. note spiega perche' l'elenco e' vuoto.", schema(), False),
    "prepare_skip_objects": (tool_prepare_skip_objects, "Prepara il salto di oggetti in stampa, irreversibile. Solo durante stampa o pausa." + CONFIRM_RULE, SKIP_SCHEMA, True),
    "confirm_skip_objects": (tool_confirm_skip_objects, "Esegue il salto di oggetti preparato, dopo il si' dell'utente." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "prepare_calibration": (tool_prepare_calibration, "Prepara una calibrazione (livellamento, vibrazioni, rumore motori): gli assi si muovono e il piatto viene sondato." + CONFIRM_RULE, schema(items={"type": "array", "items": {"type": "string", "enum": list(CALIBRATION_BITS)}}), True),
    "confirm_calibration": (tool_confirm_calibration, "Esegue la calibrazione preparata, dopo il si' dell'utente." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "prepare_answer": (tool_prepare_answer, "Prepara la risposta a un messaggio della stampante Bambu (un pulsante di attention[].answers: id e code). I messaggi di sicurezza richiedono il si' dell'utente." + CONFIRM_RULE, schema(code={"type": "string", "description": "attention[].code del messaggio"}, action={"type": "integer", "description": "id del pulsante da attention[].answers"}), True),
    "confirm_answer": (tool_confirm_answer, "Invia la risposta preparata al messaggio della stampante, dopo il si' dell'utente. Rifiuta se la stampante non lo chiede più." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "prepare_load_filament": (tool_prepare_load_filament, "Prepara il carico della bobina esterna: l'ugello si scalda." + CONFIRM_RULE, schema(), True),
    "confirm_load_filament": (tool_confirm_load_filament, "Esegue il carico della bobina esterna preparato, dopo il si' dell'utente." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "prepare_unload_filament": (tool_prepare_unload_filament, "Prepara lo scarico della bobina esterna: l'ugello si scalda." + CONFIRM_RULE, schema(), True),
    "confirm_unload_filament": (tool_confirm_unload_filament, "Esegue lo scarico della bobina esterna preparato, dopo il si' dell'utente." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
    "set_nozzle": (tool_set_nozzle, "Dichiara l'ugello montato (diametro e tipo), scritto nella stampante. Solo a stampante ferma.", schema(diameter={"type": "number", "enum": list(NOZZLE_DIAMETERS)}, type={"type": "string", "enum": list(NOZZLE_TYPES)}, **KEY), True),
    "set_spool": (tool_set_spool, "Dichiara un filamento (profilo filamento e colore RRGGBBAA), scritto nella stampante: la bobina esterna (solo a stampante ferma) o lo slot AMS indicato (anche durante la stampa).", optional_props(("profile_id", "color"), profile_id={"type": "string", "description": "Id da printer_info, choices.spool_profiles"}, color={"type": "string", "description": "RRGGBBAA esadecimale maiuscolo"}, slot={"type": "string", "pattern": "^(?:[A-D][1-4]|HT[1-9])$", "description": "Slot AMS da modificare, per esempio A2 o HT1. Senza: la bobina esterna."}, **KEY), True),
    "read_filament": (tool_read_filament, "Rilegge il tag RFID di uno slot AMS (la bobina gira). Mai mentre quell'AMS alimenta la stampa.", schema(slot={"type": "string", "pattern": "^(?:[A-D][1-4]|HT[1-9])$", "description": "Slot AMS, per esempio A1 o HT1"}, **KEY), True),
    "ams_dry": (tool_ams_dry, "Asciuga un AMS 2 Pro o AMS HT (asciugatura con riscaldatore). Mai durante una stampa; l'AMS HT arriva a 85 °C, gli altri a 65 °C.", optional_props(("unit", "action"), unit={"type": "string", "description": "Lettera AMS A-D oppure l'id riportato dalla stampante"}, action={"type": "string", "enum": ["start", "stop"]}, temp={"type": "integer", "description": "Gradi Celsius, 45-65 oppure 45-85 per AMS HT"}, hours={"type": "integer", "description": "Ore di asciugatura, 1-24"}, **KEY), True),
    "set_plate": (tool_set_plate, "Dichiara il piatto montato (nomi OrcaSlicer). La A1 non lo memorizza: lo tiene Pygmy e lo riporta in printer_info.", schema(plate={"type": "string", "enum": list(PLATE_TYPES)}), True),
    "delete_file": (tool_delete_file, "Elimina un file pronto da stampare.", schema(file_id={"type": "integer"}), True),
    "rename_file": (tool_rename_file, "Rinomina un file pronto da stampare.", schema(file_id={"type": "integer"}, name={"type": "string", "description": "Nuovo nome senza estensione"}), True),
    "ready_files": (tool_ready_files, "File affettati nella cartella di Pygmy, i piu recenti prima, pronti per prepare_print_start.", schema(), False),
    "queue_add": (tool_queue_add, "Mette un file in coda per questa stampante. own=true: la voce possiede il file e quando viene rimossa senza altre voci il file viene eliminato.", optional_props(("file_id",), own={"type": "boolean"}), True),
    "queue_remove": (tool_queue_remove, "Rimuove una voce dalla coda. Se own e nessun altro uso del file, elimina anche il file.", schema(id={"type": "integer"}), True),
    "printer_files": (tool_printer_files, "The printer's recent files, newest first, with the result of the last print of each and whether the file is still on the printer. limit defaults to 5, 0 lists all. note explains a listing that is still being read or could not be read.", optional_props((), limit={"type": "integer", "description": "How many files, default 5; 0 = all"}), False),
    "queue_list": (tool_queue_list, "Coda di questa stampante, la piu' vecchia prima.", schema(), False),
    "request_print": (tool_request_print, "Mette in coda un link Printables o Thingiverse per Orca-Cad, che lo scarica e lo affetta. draft=true: Pygmy scarica soltanto e la richiesta si ferma in draft con facts (piatti, colori) finche' l'app non manda slice_request.", optional_props(("url", "copies"), url={"type": "string", "description": "https://www.printables.com/..."}, copies={"type": "integer", "minimum": 1, "maximum": 20, "description": "How many copies of the model Orca-Cad should put on the plate (default 1)"}, draft={"type": "boolean"}), True),
    "slice_request": (tool_slice_request, "Affetta una richiesta in draft: stampante (anche diversa), uno slot per colore del modello, impostazioni, copie. standard=true ignora choices.", optional_props(("id", "slots"), id={"type": "integer"}, slots={"type": "array", "items": {"type": "string"}, "description": "Uno slot per colore, nell'ordine di facts.colors"}, choices={"type": "object"}, copies={"type": "integer", "minimum": 1, "maximum": 20}, standard={"type": "boolean"}), True),
    "print_requests": (tool_print_requests, "Richieste di link aperte (pending, working, ready, failed). Con id e status la richiesta avanza: working quando Orca-Cad la prende, ready con file_id quando il file e' su Pygmy, failed con note se non riesce. Una richiesta annullata dall'utente da' errore: fermati.", {"type": "object", "properties": {"printer": {"type": "string", "description": "Alias della stampante, per esempio a1"}, "id": {"type": "integer"}, "status": {"type": "string", "enum": list(REQUEST_MOVES)}, "file_id": {"type": "integer"}, "file_ids": {"type": "array", "items": {"type": "integer"}, "description": "Un file per piatto, in ordine di stampa"}, "note": {"type": "string"}, "done": {"type": "integer", "description": "Vecchia forma di status=done"}}, "required": ["printer"], "additionalProperties": False}, False),
    "reply_request": (tool_reply_request, "Risposta dell'utente a una richiesta blocked (per esempio una scelta o un codice richiesti): la richiesta torna pending con il campo reply per Orca-Cad.", schema(request_id={"type": "integer"}, reply={"type": "string"}), True),
    "cancel_request": (tool_cancel_request, "Annulla una richiesta di link aperta.", schema(request_id={"type": "integer"}), True),
    "prepare_gcode": (tool_prepare_gcode, "Prepara l'invio di G-code grezzo. Pygmy non controlla i limiti del G-code grezzo." + CONFIRM_RULE, schema(gcode={"type": "string", "description": "G-code da inviare, max 2000 caratteri"}), True),
    "confirm_gcode": (tool_confirm_gcode, "Invia il G-code preparato, dopo il si' dell'utente." + CONFIRM_RULE, schema(**TOKEN, **KEY), True),
}


def visible_tools():
    return {name: tool for name, tool in TOOLS.items() if CFG.get("control") or not tool[3]}


def rpc_result(req_id, result):
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def rpc_error(req_id, code, message):
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def call_tool(req_id, params):
    entry = visible_tools().get(params.get("name"))
    if entry is None and getattr(APP_CALL, "on", False):
        entry = APP_TOOLS.get(params.get("name"))
    if entry is None:
        return rpc_error(req_id, -32602, "Tool sconosciuto")
    args = params.get("arguments")
    required = entry[2].get("required", ["printer"])  # APP_TOOLS declare no schema but do take printer
    if not isinstance(args, dict) or ("printer" in required and not isinstance(args.get("printer"), str)):
        return rpc_error(req_id, -32602, "Argomento printer mancante")
    try:
        return rpc_result(req_id, {"content": entry[0](args), "isError": False})
    except ToolError as err:
        return rpc_result(req_id, {"content": as_text({"errore": str(err)}), "isError": True})


def dispatch(msg):
    """Return the JSON-RPC response, or None for a notification."""
    if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
        return rpc_error(None, -32600, "Richiesta non valida")
    if "id" not in msg:
        return None
    req_id, method = msg["id"], msg["method"]
    params = msg.get("params")
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        return rpc_result(req_id, {
            "protocolVersion": params.get("protocolVersion", DEFAULT_PROTOCOL),
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "pygmy-mcp", "version": "0.3.0"},
        })
    if method == "ping":
        return rpc_result(req_id, {})
    if method == "tools/list":
        tools = [{"name": n, "description": t[1], "inputSchema": t[2]} for n, t in visible_tools().items()]
        return rpc_result(req_id, {"tools": tools})
    if method == "tools/call":
        return call_tool(req_id, params)
    return rpc_error(req_id, -32601, "Metodo non supportato")


def parse_model_put(path):
    """Split /model/<printer>/<file name>[?engine=&slot=&choices=]; no query keeps the plain upload (?draft=1: do_PUT)."""
    raw_path, _, query = path.partition("?")
    alias, _, name = urllib.parse.unquote(raw_path.removeprefix("/model/")).partition("/")
    q = urllib.parse.parse_qs(query)
    engine = (q.get("engine") or [None])[0]
    slot = (q.get("slot") or [None])[0]
    choices = (q.get("choices") or [None])[0]
    if choices is not None:
        try:
            choices = json.loads(choices)
        except ValueError:
            raise ToolError("choices deve essere un oggetto") from None
        if not isinstance(choices, dict):
            raise ToolError("choices deve essere un oggetto")
    return alias, name, engine, slot, choices


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60

    def log_message(self, *args):
        pass

    def packed(self, data):
        """(data, gzipped). Text answers shrink to a third: a 5G link relayed by Tailscale stalls on 200 KB pages."""
        if len(data) < 1400 or "gzip" not in self.headers.get("Accept-Encoding", ""):
            return data, False
        return gzip.compress(data, 6), True

    def reply(self, code, body=None):
        data = b"" if body is None else json.dumps(body).encode()
        data, zipped = self.packed(data)
        self.send_response(code)
        if data:
            self.send_header("Content-Type", "application/json")
        if zipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def pair(self):
        """No bearer: a new device trades the 6-digit code from Add a device for its key."""
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length", ""))
            body = json.loads(self.rfile.read(length)) if 0 <= length <= 1024 else {}
        except (ValueError, RecursionError):
            body = {}
        key = devices.redeem(body.get("code") if isinstance(body, dict) else None)
        return self.reply(200, {"key": key}) if key else self.reply(400, {"errore": "code not valid"})

    def pair_request(self):
        """No bearer: Home Assistant asks to connect; the app allows or denies it."""
        self.close_connection = True
        try:
            length = int(self.headers.get("Content-Length", ""))
            body = json.loads(self.rfile.read(length)) if 0 <= length <= 1024 else None
        except (ValueError, RecursionError):
            body = None
        if not isinstance(body, dict):
            return self.reply(400, {"error": 'body must be {"name": str}'})
        name = body.get("name", "Home Assistant")
        if not DB_PATH:
            return self.reply(503, {"error": "Pygmy has no database: pairing needs control mode"})
        mode = ha_mode()
        if mode != "integration":
            return self.reply(503, {"error": ha_refusal()})
        ip = self.client_address[0]
        try:
            rid = devices.request(name, ip)
        except ValueError as err:
            return self.reply(429 if str(err).startswith("too many") else 400, {"error": str(err)})
        if DB is not None:
            name = name.strip()
            text = f"{name} ({ip}) wants to connect to Pygmy. Open the app to allow it."
            threading.Thread(target=notify.dispatch, args=(DB, f"{name} wants to connect", text, "/app"),
                             daemon=True).start()
        self.reply(200, {"request": rid})

    def pair_poll(self, rid):
        self.close_connection = True
        state = devices.poll(rid)
        if state is None:
            return self.reply(404, {"error": "unknown request"})
        self.reply(200, state)

    def machine(self):
        """Name of the machine owning the bearer token, or None."""
        header = self.headers.get("Authorization", "").encode()
        found = None
        for name, token in CFG["tokens"].items():
            if hmac.compare_digest(header, b"Bearer " + token.encode()):
                found = name
        if found is None and DB_PATH and header.startswith(b"Bearer "):
            name = devices.cached_check(header[7:].decode(errors="replace"))
            if name is not devices.UNKNOWN:
                found = name
            else:
                try:
                    db = sqlite3.connect(DB_PATH)
                    try:
                        found = devices.check(db, header[7:].decode(errors="replace"))
                    finally:
                        db.close()
                except sqlite3.Error:
                    found = None
        return found

    def refuse(self):
        self.close_connection = True
        self.reply(401 if self.machine() is None else 405)

    do_DELETE = refuse

    def send_bytes(self, ctype, data):
        zipped = False
        if ctype.startswith(("text/", "application/json")):  # images are already compressed
            data, zipped = self.packed(data)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if zipped:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path in STATIC:  # PWA files: no data in them, no token
            self.close_connection = True
            ctype, name = STATIC[self.path]
            return self.send_bytes(ctype, APP_PAGE.with_name(name).read_bytes())
        if self.path.split("?")[0] == "/":
            # The bare address typed in a browser opens the app (a browser keeps the #k=... part through a redirect).
            self.close_connection = True
            self.send_response(302)
            self.send_header("Location", "/app")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path.split("?")[0] == "/app":
            # Static page, no data in it: everything it shows needs the bearer token.
            self.close_connection = True
            return self.send_bytes("text/html; charset=utf-8", APP_PAGE.read_bytes())
        if self.path.startswith("/pair/request/"):
            return self.pair_poll(self.path.removeprefix("/pair/request/"))
        if self.path.startswith("/ha/"):
            return self.ha_get()
        if self.path.startswith("/camera/"):
            return self.camera_path(self.path.removeprefix("/camera/"))
        if self.path.startswith("/stream/"):
            return self.stream(*self.path.removeprefix("/stream/").partition("/")[::2])
        if self.path.startswith("/requests/") and self.path.endswith("/file"):
            return self.model_file(self.path.removeprefix("/requests/").removesuffix("/file"))
        if not self.path.startswith("/photo/"):
            return self.refuse()
        # No bearer here: a phone opens this link, so the unguessable short-lived id is the credential.
        self.close_connection = True
        photo = PHOTOS.get(self.path.removeprefix("/photo/"))
        if photo is None or photo[0] <= time.time():
            return self.reply(404)
        self.send_response(200)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(photo[1])))
        self.end_headers()
        self.wfile.write(photo[1])

    def ha_get(self):
        """Polled by the Home Assistant integration (bearer): topic store, photos, events."""
        if self.machine() is None:
            self.close_connection = True
            return self.reply(401, {"error": "missing or wrong key: pair this device again"})
        refused = ha_refusal()
        if refused:
            return self.reply(503, {"error": refused})
        if HA is None:
            return self.reply(503, {"error": "Pygmy is still starting"})
        url = urllib.parse.urlsplit(self.path)
        try:
            since = int(urllib.parse.parse_qs(url.query).get("since", [""])[0] or -1)
        except ValueError:
            return self.reply(400, {"error": "since must be a whole number"})
        if url.path == "/ha/snapshot":
            REQUEST.host = self.headers.get("Host", "")  # the RTSP address falls back to the one the client used
            return self.reply(200, ha_snapshot(since))
        if url.path == "/ha/events":
            with HA._lock:
                events = [{"seq": n, "alias": alias, "event_type": e.get("event_type"), "title": e.get("title"),
                           "message": e.get("message")} for n, alias, e in HA.events if n > since]
                seq = HA.seq
            return self.reply(200, {"epoch": HA.epoch, "seq": seq, "events": events})
        if url.path.startswith("/ha/photo/"):
            alias = url.path.removeprefix("/ha/photo/")
            if alias not in CFG["printers"]:
                return self.reply(404, {"error": f"no printer {alias}"})
            with HA._lock:
                photo = HA.store.get(f"pygmy/{alias}/photo")
            if not isinstance(photo, bytes):
                return self.reply(404, {"error": "no photo yet"})
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(photo)))
            self.end_headers()
            return self.wfile.write(photo)
        return self.reply(404, {"error": "unknown /ha endpoint"})

    def ha_command(self, msg):
        refused = ha_refusal()
        if refused:
            return self.reply(503, {"error": refused})
        topic, payload = (msg.get("topic"), msg.get("payload")) if isinstance(msg, dict) else (None, None)
        if not isinstance(topic, str) or not isinstance(payload, (str, int, float)):
            return self.reply(400, {"error": "body must be {\"topic\": str, \"payload\": str}"})
        if HA is None:
            return self.reply(503, {"error": "Pygmy is still starting"})
        why = HA.handle(topic, str(payload))
        return self.reply(400, {"error": why}) if why else self.reply(200, {"ok": True})

    def ha_accessories(self, msg):
        refused = ha_refusal()
        if refused:
            return self.reply(503, {"error": refused})
        try:
            ACC.post(msg)
        except ValueError as err:
            return self.reply(400, {"error": str(err)})
        return self.reply(200, {"ok": True})

    def stream(self, alias, rest):
        """Camera for Obico and Home Assistant: /stream/<printer>/<token> is MJPEG, .../<token>.jpg one frame.

        Those clients cannot send the bearer, so a separate long token (PYGMY_STREAM_TOKEN) is the credential.
        """
        self.close_connection = True
        token, still = rest.removesuffix(".jpg"), rest.endswith(".jpg")
        want = CFG.get("stream_token", "")
        if len(want) < 16 or not hmac.compare_digest(token.encode(), want.encode()):
            return self.reply(401)
        if alias not in CFG["printers"]:
            return self.reply(404)
        try:
            feed = feed_of(alias)
            jpeg = feed.latest()
        except (ToolError, camera.CameraError):
            return self.reply(502)
        if still:
            return self.send_bytes("image/jpeg", jpeg)
        self.send_response(200)
        self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        last = None
        try:
            while True:
                if jpeg is not last:
                    self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                     + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                    self.wfile.flush()
                    last = jpeg
                time.sleep(0.5)
                jpeg = feed.latest(max_age_s=1.0)
        except (OSError, camera.CameraError):
            pass  # Client gone or camera lost: the viewer reconnects.

    def model_file(self, rid):
        """The phone's model for Orca-Cad, bearer only."""
        self.close_connection = True
        if self.machine() is None:
            return self.reply(401)
        row = DB.execute("SELECT r.file_name, m.data FROM models m JOIN print_requests r ON r.id = m.request_id "
                         "WHERE m.request_id=?", (int(rid),)).fetchone() if rid.isdigit() else None
        if row is None:
            return self.reply(404)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", f'attachment; filename="{row[0]}"')
        self.send_header("Content-Length", str(len(row[1])))
        self.end_headers()
        self.wfile.write(row[1])

    def camera_path(self, rest):
        """The app's one-frame fetch (bearer)."""
        path, _, _ = rest.partition("?")
        return self.camera_frame(path)

    def camera_frame(self, alias):
        """One JPEG for the phone page; the light is left as it is."""
        self.close_connection = True
        if self.machine() is None:
            return self.reply(401)
        if alias not in CFG["printers"]:
            return self.reply(404)
        try:
            jpeg = capture_jpeg(CFG["printers"][alias])
        except ToolError:
            return self.reply(502)
        self.send_bytes("image/jpeg", jpeg)

    def do_PUT(self):
        self.close_connection = True
        machine = self.machine()
        if machine is None:
            return self.reply(401)
        model = self.path.startswith("/model/")
        if not CFG.get("control") or not (model or self.path.startswith("/upload/")):
            return self.reply(404)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 < length <= MAX_UPLOAD:
            return self.reply(413)
        print(f"{machine} upload", file=sys.stderr, flush=True)
        try:
            if model:  # /model/<printer>/<file name>[?engine=&slot=&choices=], from the phone.
                alias, name, engine, slot, choices = parse_model_put(self.path)
                draft = urllib.parse.parse_qs(self.path.partition("?")[2]).get("draft") == ["1"]
                result = upload_model(alias, name, self.rfile.read(length), engine=engine, slot=slot, choices=choices,
                                      draft=draft)
            else:
                result = upload_file(self.path.removeprefix("/upload/"), self.rfile.read(length))
        except ToolError as err:
            return self.reply(400, {"errore": str(err)})
        self.reply(200, result)

    def do_POST(self):
        if self.path == "/pair":
            return self.pair()
        if self.path == "/pair/request":
            return self.pair_request()
        machine = self.machine()
        if machine is None:
            self.close_connection = True
            return self.reply(401, {"error": "missing or wrong key: pair this device again"} if self.path in ("/ha/command", "/ha/accessories") else None)
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY:
            self.close_connection = True
            return self.reply(413)
        try:
            msg = json.loads(self.rfile.read(length))
        except ValueError:
            return self.reply(400, rpc_error(None, -32700, "JSON non valido"))
        if isinstance(msg, dict) and msg.get("method") == "tools/call":
            name = (msg.get("params") or {}).get("name") if isinstance(msg.get("params"), dict) else None
            if name != "status":  # The phone page polls status every 2 s.
                print(f"{machine} tools/call {name if name in TOOLS or name in APP_TOOLS else '?'}", file=sys.stderr, flush=True)
        if self.path == "/ha/command":
            return self.ha_command(msg)
        if self.path == "/ha/accessories":
            return self.ha_accessories(msg)
        APP_CALL.on = self.headers.get("X-Pygmy-App") == "1"
        REQUEST.host = self.headers.get("Host", "")
        REQUEST.machine = machine
        response = dispatch(msg)
        self.reply(202) if response is None else self.reply(200, response)


HA_ENGLISH = (  # the shared tools still word some refusals in Italian (the app maps them); HA gets English
    (r"^(\w+) su (\S+): ", r"\1 on \2: "),
    (r"esito non osservato: usa recheck, nessun reinvio automatico", "outcome not observed: run recheck, nothing is resent"),
    (r"Comando luce non partito", "Light command not sent"),
    (r"Comando non partito: nessun reinvio automatico, riprova con una chiave nuova", "Command not sent: nothing is resent, try again"),
    (r"Comando non partito", "Command not sent"),
    (r"Collegamento diretto con (\S+) non disponibile", r"No direct link to \1"),
    (r"(\S+) non connessa: movimento rifiutato", r"\1 is not connected"),
    (r"(\S+) ancora disconnessa: blocco mantenuto", r"\1 is still disconnected"),
    (r"(\S+) nello stato (\S+)", r"\1 is in state \2"),
    (r"AMS (\S+) sta alimentando la stampa: rileggi a stampa finita", r"AMS \1 is feeding the print: read it again when the print ends"),
    (r"idempotency_key mancante: stringa di 8-128 caratteri", "idempotency key missing"),
    (r"idempotency_key gia' usata per un comando diverso", "idempotency key already used for another command"),
    (r"Profilo di (\S+) mancante o non valido: comando rifiutato", r"The profile of \1 is missing or invalid: command refused"),
    (r"Limite (\S+) senza valore o fonte nel profilo: comando rifiutato", r"Limit \1 has no value or source in the profile: command refused"),
    (r"Token di conferma mancante", "Confirmation token missing"),
    (r"Token di conferma non valido, scaduto o per un altro comando", "Confirmation token invalid, expired or for another command"),
    (r"token mancante o scaduto: rifai prepare_\.\.\.", "Token missing or expired: prepare the command again"),
    (r"Temperatura fuori limite: massimo (\S+) gradi per (\S+)", r"Temperature out of range: \2 maximum is \1 degrees"),
    (r"heater deve essere nozzle o bed", "heater must be nozzle or bed"),
    (r"target deve essere un intero in gradi Celsius", "target must be a whole number in degrees Celsius"),
    (r"level deve essere un intero tra 1 e 4", "level must be a whole number from 1 to 4"),
    (r"fan deve essere part, aux o chamber", "fan must be part, aux or chamber"),
    (r"percent deve essere un intero tra 0 e 100", "percent must be a whole number from 0 to 100"),
    (r"module deve essere un modulo xcam valido", "module must be a valid xcam module"),
    (r"enabled deve essere true o false", "enabled must be true or false"),
    (r"on deve essere true o false", "on must be true or false"),
    (r"light deve essere una stringa", "light must be a string"),
    (r"sensitivity deve essere low, medium o high", "sensitivity must be low, medium or high"),
    (r"mode deve essere auto, on o off", "mode must be auto, on or off"),
    (r"process deve essere il nome di un profilo di stampa", "process must be the name of a print profile"),
    (r"option deve essere un'opzione di stampa valida", "option must be a valid print option"),
    (r"slot deve essere da A1 a D4 o da HT1 a HT9", "slot must be A1 to D4 or HT1 to HT9"),
    (r"\s*\u00b0C", " C"),
)
# Words that only Italian text has: a refusal still carrying one is not English yet.
ITALIAN_WORDS = re.compile(r"\b(non|deve|essere|stato|stampa|stampante|comando|mancante|rifiutat\w*|disponibile|nello|senza|fuori|ancora|"
                           r"gia|una|degli|della|chiave|riprova|usa|prima|solo|trovat\w*)\b", re.I)


def ha_english(text, action=None):
    """A refusal as Home Assistant sees it: English and ASCII. Text no table entry covers is logged and replaced
    by a generic line that still names the action."""
    out = text
    for pattern, repl in HA_ENGLISH:
        out = re.sub(pattern, repl, out)
    if out.isascii() and not ITALIAN_WORDS.search(out):
        return out
    print(f"warning: ha: untranslated refusal for {action or 'command'}: {text}", file=sys.stderr, flush=True)
    return f"{action or 'command'} refused by Pygmy"


def ha_action(alias, action, value, key):
    try:
        return _ha_action(alias, action, value, key)
    except ToolError as err:
        raise ToolError(ha_english(str(err), action)) from None


def _ha_action(alias, action, value, key):
    """The only commands Home Assistant may send (spec 8.6): never a print start."""
    if not ha_shared(alias):
        raise ToolError(f"{(HA._printer_name(alias) if HA else alias)} is not shared with Home Assistant (Pygmy, printer Options)")
    if action == "light":
        return set_light(CFG["printers"][alias], value)
    if action.startswith("light_"):
        slug = action[len("light_"):]
        light = next((l for l in read_status(alias).get("lights") or []
                      if ha_mqtt.light_slug(l.get("name")) == slug), None)
        if light is None:
            raise ToolError(f"Unknown light '{slug}'")
        return set_light(CFG["printers"][alias], value, light["name"])
    if action == "plate_cleared":
        return set_plate_pending(alias, False)
    if action in ("pause", "resume", "stop"):
        require_support(alias, action)
        if action == "stop":
            AXES.pop(alias, None)
        return command_reply(execute(alias, action, {}, key))
    if action == "speed":
        return tool_set_print_speed({"printer": alias, "level": value, "idempotency_key": key})
    if action in ("fan_part", "fan_aux", "fan_chamber"):
        return tool_set_fan({"printer": alias, "fan": action[4:], "percent": value, "idempotency_key": key})
    if action.startswith("opt_") and action[4:] in ("auto_recovery", "sound_enable",
                                                    "filament_tangle_detect", "pygmy_spaghetti",
                                                    "pygmy_spaghetti_pause", "pygmy_start_photo"):
        return tool_set_print_option({"printer": alias, "option": action[4:], "enabled": value,
                                      "idempotency_key": key})
    if action == "clear_errors":
        return tool_clear_errors({"printer": alias, "idempotency_key": key})
    if action == "dismiss_spaghetti":
        return tool_dismiss_spaghetti({"printer": alias})
    if action.startswith("read_"):
        return tool_read_filament({"printer": alias, "slot": value, "idempotency_key": key})
    if action in ("dry_start", "dry_stop"):
        args = {"printer": alias, "unit": value["letter"], "action": action[4:], "idempotency_key": key}
        args.update({k: value[k] for k in ("temp", "hours") if k in value})
        return tool_ams_dry(args)
    if action == "plate_detection":
        payload = {"xcam": {"command": "xcam_control_set", "module_name": "buildplate_marker_detector",
                            "control": bool(value), "print_halt": True}}
        if not link_of(alias).publish(with_sequence(payload)):
            raise ToolError("Comando non partito")
        return
    raise ToolError(f"Home Assistant may not send the action '{action}'")


HA_MODES = ("off", "integration", "mqtt")
HA_MQTT_KEYS = ("ha_mode", "ha_mqtt_host", "ha_mqtt_port", "ha_mqtt_user", "ha_mqtt_password")
_INSTANCE = []  # fallback when there is no database


def _ha_rows():
    """The Home Assistant settings (printer='*'). First run (or an older install): ha_mode is derived from the old
    MQTT switch / PYGMY_HA_MQTT_* env, the old switch rows are dropped."""
    env = os.environ
    seed = {"ha_mode": "mqtt" if env.get("PYGMY_HA_MQTT_HOST") else "integration", "ha_mqtt_host": env.get("PYGMY_HA_MQTT_HOST", ""),
            "ha_mqtt_port": env.get("PYGMY_HA_MQTT_PORT", "1883"), "ha_mqtt_user": env.get("PYGMY_HA_MQTT_USER", ""),
            "ha_mqtt_password": env.get("PYGMY_HA_MQTT_PASSWORD", "")}
    if DB is None:  # no database (control mode off): the env is the only source
        return seed
    rows = dict(DB.execute("SELECT key, value FROM settings WHERE printer='*' AND (key LIKE 'ha_mqtt_%' OR key='ha_mode')").fetchall())
    if "ha_mode" not in rows:
        if rows.get("ha_mqtt_on") == "1":
            seed["ha_mode"] = "mqtt"
        elif "ha_mqtt_on" in rows:
            seed["ha_mode"] = "integration"
        for key, value in {**seed, **rows}.items():
            if key not in ("ha_mqtt_on", "ha_mqtt_announce"):
                DB.execute("INSERT OR REPLACE INTO settings VALUES ('*', ?, ?)", (key, value))
        DB.execute("DELETE FROM settings WHERE printer='*' AND key IN ('ha_mqtt_on', 'ha_mqtt_announce')")
        DB.commit()
        rows = {**rows, "ha_mode": seed["ha_mode"]}
    return {**seed, **{k: v for k, v in rows.items() if k in seed}}


def ha_mode():
    mode = _ha_rows()["ha_mode"]
    return mode if mode in HA_MODES else "integration"


def instance_id():
    """16 hex chars naming this Pygmy install, kept in settings."""
    if DB is None:
        if not _INSTANCE:
            _INSTANCE.append(secrets.token_hex(8))
        return _INSTANCE[0]
    row = DB.execute("SELECT value FROM settings WHERE printer='*' AND key='instance_id'").fetchone()
    if row:
        return row[0]
    value = secrets.token_hex(8)
    DB.execute("INSERT OR IGNORE INTO settings VALUES ('*', 'instance_id', ?)", (value,))
    DB.commit()
    return DB.execute("SELECT value FROM settings WHERE printer='*' AND key='instance_id'").fetchone()[0]


def ha_refusal():
    """Why /ha/* is closed in the current mode, or None."""
    mode = ha_mode()
    if mode == "mqtt":
        return "Home Assistant is set to MQTT in Pygmy settings"
    if mode == "off":
        return "Home Assistant is off in Pygmy settings"
    return None


def _ha_port(text):
    try:
        port = int(text)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _ha_missing(cfg):
    """Why the broker settings cannot be used, or None."""
    if not cfg["ha_mqtt_host"]:
        return "enter the broker host"
    if _ha_port(cfg["ha_mqtt_port"]) is None:
        return "the port must be a number between 1 and 65535"
    if bool(cfg["ha_mqtt_user"]) != bool(cfg["ha_mqtt_password"]):  # both empty = an anonymous broker
        return "set both the broker user and password, or neither"
    return None


def ha_mqtt_get():
    cfg = _ha_rows()
    return {"mode": ha_mode(), "host": cfg["ha_mqtt_host"], "port": _ha_port(cfg["ha_mqtt_port"]) or 1883,
            "user": cfg["ha_mqtt_user"], "password_set": bool(cfg["ha_mqtt_password"])}


ANNOUNCER = announce.Announcer()


def _announce_for(mode):
    """mDNS announce only while the mode is integration; a failure is logged, never raised."""
    try:
        if mode != "integration" or "port" not in CFG or not DB_PATH:  # no port = not serving (unit tests); no database = no pairing
            ANNOUNCER.stop()
            return
        bind = urllib.parse.urlsplit(CFG.get("local_url", "")).hostname or "0.0.0.0"
        why = ANNOUNCER.start(bind, CFG["port"], instance_id())
    except Exception as err:
        why = f"could not announce on the network: {err}"
    if why:
        print(f"ha: {why}", file=sys.stderr, flush=True)


def on_ha_mode(mode, **connect):
    """Make the transports match the mode (mDNS announcer and MQTT). Returns why MQTT is not connected, or None."""
    _announce_for(mode)
    if HA is None:
        return "the Home Assistant bridge is not running" if mode == "mqtt" else None
    if mode != "mqtt":
        HA.disconnect_mqtt(clear=True)
        return None
    cfg = _ha_rows()
    error = _ha_missing(cfg)
    if error:
        HA.disconnect_mqtt()  # never keep talking to the previous broker
        return error
    try:
        return HA.connect_mqtt(cfg["ha_mqtt_host"], int(cfg["ha_mqtt_port"]), cfg["ha_mqtt_user"], cfg["ha_mqtt_password"], **connect)
    except Exception as err:
        return f"could not start MQTT: {err}"


def ha_mqtt_set(args):
    """Save the mode and broker fields and apply the mode live. Returns the settings plus "error" (why MQTT is not connected, or None).
    The fields are always saved, even when the broker cannot be reached: the user sees what he typed and the reason."""
    if "mode" in args and args["mode"] not in HA_MODES:
        return {**ha_mqtt_get(), "error": "mode must be off, integration or mqtt"}
    cfg = _ha_rows()
    for key, name in (("ha_mqtt_host", "host"), ("ha_mqtt_user", "user")):
        if name in args:
            cfg[key] = str(args[name] or "").strip()
    if "port" in args:
        cfg["ha_mqtt_port"] = str(args["port"] or "1883").strip()
    if args.get("clear_password") is True:
        cfg["ha_mqtt_password"] = ""
    elif args.get("password"):
        cfg["ha_mqtt_password"] = str(args["password"])
    if "mode" in args:
        cfg["ha_mode"] = args["mode"]
    elif cfg["ha_mode"] not in HA_MODES:
        cfg["ha_mode"] = "integration"
    if DB is not None:
        for key in HA_MQTT_KEYS:
            DB.execute("INSERT OR REPLACE INTO settings VALUES ('*', ?, ?)", (key, cfg[key]))
        DB.commit()
    error = on_ha_mode(cfg["ha_mode"])
    return {**ha_mqtt_get(), "error": error}


def start_ha():
    """Always build the HA bridge (topic store); MQTT only when the mode is mqtt with a usable broker."""
    env = os.environ
    from ha_mqtt import HaBridge
    names = parse_pairs(env["PYGMY_HA_NAMES"]) if env.get("PYGMY_HA_NAMES") else {}
    names = {**{alias: entry.get("name") for alias, entry in onboard.load_store(store_path()).items()}, **names}

    def snapshot(alias):
        try:
            return feed_of(alias).latest(max_age_s=10.0)
        except Exception:  # (ToolError, camera.CameraError) and the rest: a photo is a bonus
            return None

    global HA
    cfg = _ha_rows()
    HA = HaBridge(None, 1883, cfg["ha_mqtt_user"], cfg["ha_mqtt_password"], list(CFG["printers"]),
                  ha_status, ha_action, names, env.get("PYGMY_HA_LANG", "en"),
                  snapshot=snapshot, profile=profile_of, ams_drying=lambda alias: onboard.ams_drying(model_code(alias)),
                  shared=ha_shared, ams_store=(_ams_map_load, _ams_map_save) if DB is not None else None,
                  accessories=lambda alias: [a for a in accessories_load() if a["printer"] == alias])
    HA.start()
    why = on_ha_mode(ha_mode(), wait=0)
    if why:
        print(f"ha: MQTT stays off: {why}", file=sys.stderr, flush=True)


def tool_devices(name, args):
    if not DB_PATH:
        raise ToolError("devices need Pygmy in control mode")
    builtin = list(CFG["tokens"])
    db = sqlite3.connect(DB_PATH)
    try:
        added = {}
        if name == "device_add":
            added = devices.add(db, args.get("name"), builtin, args.get("origin"))
        elif name == "device_remove":
            devices.remove(db, args.get("name"), builtin)
        elif name == "device_cancel":
            devices.cancel(args.get("name"))
        return as_text({**added, "devices": devices.listing(db, builtin, getattr(REQUEST, "machine", None))})
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


def tool_pair_requests(args):
    if not DB_PATH:
        return as_text([])
    db = sqlite3.connect(DB_PATH)
    try:
        return as_text(devices.pending(db=db))
    finally:
        db.close()


def tool_pair_answer(args):
    if not DB_PATH:
        raise ToolError("devices need Pygmy in control mode")
    db = sqlite3.connect(DB_PATH)
    try:
        return as_text(devices.answer(db, args.get("id"), args.get("allow") is True, list(CFG["tokens"]),
                                         getattr(REQUEST, "machine", None)))
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


def tool_notify(name, args):
    if not DB_PATH:
        raise ToolError("notifications need Pygmy in control mode")
    db = sqlite3.connect(DB_PATH)
    try:
        return as_text(notify.app_call(db, name, args))
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


def start_notify():
    """Pygmy's own alerts (Web Push, Telegram): they need state.db for settings and subscriptions."""
    global NOTIFIER
    if not DB_PATH:
        return
    def name(alias):
        return (onboard.load_store(store_path()).get(alias) or {}).get("name")
    NOTIFIER = notify.Notifier(DB_PATH, lambda: list(CFG["printers"]), lambda alias: status_dict({"printer": alias}),
                               name, os.environ.get("PYGMY_HA_LANG", "en"), os.environ.get("PYGMY_PUBLIC_URL", ""),
                               # /photo/ needs no token (unguessable id), so the phone opens the push image itself,
                               # on the same public base the notification already uses.
                               photo=lambda alias: latest_frame(alias, 10.0),
                               photo_url=lambda jpeg: store_photo(jpeg, os.environ.get("PYGMY_PUBLIC_URL") or None))
    NOTIFIER.start()


def parse_pairs(text):
    pairs = dict(item.split("=", 1) for item in text.split(",") if item)
    if not pairs:
        raise ValueError("empty list")
    return pairs


def start_links():
    """One link per printer in the app store (the only source of printers)."""
    for alias, entry in onboard.load_store(store_path()).items():
        if alias not in LINKS:
            add_link(alias, entry)


# --- Printers added from the app (spec 2026-11-12-add-printer). Access codes never leave this section. ---

HA = None
ADD_LOCK = threading.Lock()
REASONS = {"unreachable": "Printer unreachable: check the IP", "not a Bambu printer": "This device does not answer like a supported printer",
           "wrong access code": "Wrong access code: check it on the printer screen", "no report": "The printer answered but sent no data: check LAN-only and Developer Mode",
           "moonraker unreachable": "Moonraker does not answer at that IP and port",
           "moonraker key": "Moonraker asks for an API key: enter it under Advanced",
           "not moonraker": "Something answers at that IP and port, but it is not Moonraker"}


def store_path():
    return Path(os.environ["STATE_DIRECTORY"]) / "printers.json"


def fingerprint_dir():
    d = Path(os.environ["STATE_DIRECTORY"]) / "fingerprints"
    d.mkdir(exist_ok=True)
    return d


def pygmy_base():
    """Pygmy's own HTTP address as seen from go2rtc on this host: the loopback /stream/ listener."""
    return f"http://127.0.0.1:{CFG.get('loopback_port', 8767)}"


def cam_orientation(alias):
    """EXIF Orientation of a Klipper webcam (Moonraker's flip/rotation); 1 for every other printer."""
    link = LINKS.get(alias)
    if not isinstance(link, MoonrakerLink):
        return 1
    try:
        link.snapshot_url()  # reads the webcam list, flips included
    except (OSError, ValueError):
        pass
    return camera.exif_orientation(*link.cam_flip)


def register_stream(alias, entry):
    """Tell go2rtc about the printer in the background: Pygmy starts at once even when go2rtc is down."""
    src = go2rtc.source_for(alias, entry, pygmy_base(), CFG.get("stream_token"), cam_orientation(alias))
    if src is None:  # jpeg printers need PYGMY_STREAM_TOKEN: nothing to register without it
        return
    threading.Thread(target=go2rtc.add_stream, args=(alias, src), daemon=True).start()


def keep_streams():
    """Re-register every stream each minute: go2rtc keeps them in memory and may have restarted."""
    while True:
        try:
            for alias, entry in onboard.load_store(store_path()).items():
                src = go2rtc.source_for(alias, entry, pygmy_base(), CFG.get("stream_token"), cam_orientation(alias))
                if src is not None:
                    go2rtc.add_stream(alias, src)
        except Exception as err:  # never the sources: they hold the access codes
            print(f"go2rtc: streams: {type(err).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def add_link(alias, entry, der=None):
    if onboard.is_klipper(entry.get("model")):  # Moonraker over HTTP: no certificate, no MQTT, no AMS.
        LINKS[alias] = MoonrakerLink(alias, entry["host"], entry.get("api_key", ""), int(entry.get("port", 7125)),
                                      light=entry.get("light"))
        CFG.setdefault("printers", {}).setdefault(alias, f"app:{alias}")
        LINKS[alias].start()
        if HA is not None:
            HA.add_alias(alias, entry.get("name"))
        return
    if der is not None:  # Pin the certificate the probe just checked.
        check_fingerprint(str(fingerprint_dir()), alias, der)
    LINKS[alias] = PrinterLink(alias, entry["host"], entry["serial"], entry["access_code"], str(fingerprint_dir()),
                               ams_drying=onboard.ams_drying(entry.get("model") or ""))
    CFG.setdefault("printers", {}).setdefault(alias, f"app:{alias}")  # unique: photo and light look the printer up by it
    LINKS[alias].start()
    register_stream(alias, entry)
    if HA is not None:
        HA.add_alias(alias, entry.get("name"))


def drop_link(alias):
    link = LINKS.pop(alias, None)
    with PF_LOCK:
        PRINTER_FILES.pop(alias, None)
    if link is not None:
        link.stop()
    FEEDS.pop(alias, None)
    WATCHES.pop(alias, None)


def checked(host, code):
    try:
        return onboard.probe(host, code)
    except onboard.ProbeError as err:
        raise ToolError(REASONS.get(err.reason, err.reason)) from None


def profile_of(alias):
    if DB is None:
        return None
    row = DB.execute("SELECT value FROM settings WHERE printer=? AND key='profile'", (alias,)).fetchone()
    if row is None:
        return None
    profile = json.loads(row[0])
    profile.setdefault("chamber_sensor", onboard.chamber_sensor(model_code(alias)))
    return profile


def learn_profile(alias, snap, raw):
    """Only a print shows what the printer really has (the chamber fan of a P1S runs only then)."""
    if DB is None or str(snap.get("state")).upper() not in ("RUNNING", "PAUSE"):
        return
    profile = onboard.learn(profile_of(alias), snap, raw)
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'profile', ?)", (alias, json.dumps(profile)))


def watch_profiles():
    while True:
        for alias in list(LINKS):
            try:
                learn_profile(alias, LINKS[alias].snapshot(), LINKS[alias].raw)
            except Exception as err:
                print(f"{alias}: profile: {err}", file=sys.stderr)
        time.sleep(10)


def app_names_models():
    """Display names and models of the printers added from the app (no access codes)."""
    try:
        store = onboard.load_store(store_path())
    except KeyError:  # no STATE_DIRECTORY
        return {}, {}
    return ({alias: e["name"] for alias, e in store.items()},
            {alias: e.get("label") or onboard.model_name(e["model"], e.get("enclosure"), profile_of(alias))
             for alias, e in store.items()})


def tool_discover_printers(args):
    managed = {link.serial for link in LINKS.values()}
    rows = [{**p, "brand": "Bambu Lab", "model_name": onboard.model_name(p["model"]), "supported": onboard.supported(p["model"]),
             "managed": p["serial"] in managed} for p in onboard.heard()]
    hosts = {(getattr(link, "host", None), getattr(link, "port", None)) for link in LINKS.values()}
    prefixes = onboard.lan_prefixes([p["ip"] for p in rows] + [h for h, _ in hosts])
    klippers = onboard.klipper_heard(prefixes, force=True) if args.get("scan") else onboard.klipper_cached()
    for k in klippers:
        rows.append({**k, "kind": "klipper", "serial": f"{k['ip']}:{k['port']}", "supported": True,
                     "model_name": onboard.model_name(k["model"]) if k["model"] else "Klipper printer",
                     "managed": (k["ip"], k["port"]) in hosts})
    return as_text({"printers": rows, "klipper_models": onboard.klipper_models()})


def tool_identify_printer(args):
    """What answers at a typed IP: Moonraker (Klipper) or else a printer that wants an access code."""
    host = (args.get("ip") or "").strip()
    if not host:
        raise ToolError("Enter the printer IP")
    for port in onboard.SCAN_PORTS:
        try:
            info = onboard.moonraker_get(host, port, "/printer/info", timeout=3)
        except onboard.ProbeError as err:
            if err.reason != "moonraker key":
                continue
            info = {"state": "?"}  # Moonraker's own refusal: it wants a key
        if "state" in info:
            name = info.get("hostname", "")
            model = onboard.guess_klipper_model(name)
            return as_text({"kind": "klipper", "ip": host, "port": port, "name": name, "model": model,
                            "model_name": onboard.model_name(model) if model else "Klipper printer"})
    return as_text({"kind": "bambu", "ip": host, "name": "", "model_name": "Bambu Lab printer"})  # nominative use only


def model_from_cfg(model):
    return bool(onboard.MODELS.get(model, {}).get("from_cfg"))


def keep_scanning_klipper():
    """Moonraker announces nothing by default: look at the LAN each minute so the app lists Klipper printers at once."""
    while True:
        try:
            ips = [p["ip"] for p in onboard.heard()] + [getattr(link, "host", None) for link in LINKS.values()]
            onboard.klipper_heard(onboard.lan_prefixes([ip for ip in ips if ip]), force=True)
        except Exception as err:
            print(f"klipper scan: {type(err).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def add_klipper(args, alias):
    host = (args.get("ip") or "").strip()
    if not host:
        raise ToolError("Enter the printer IP")
    model = args.get("model") or ""
    if not onboard.is_klipper(model):
        raise ToolError("Pick the printer model")
    try:
        port = int(args.get("port") or onboard.MOONRAKER_PORT)
    except (TypeError, ValueError):
        port = 0
    if not 0 < port < 65536:
        raise ToolError("The Moonraker port is a number up to 65535")
    api_key = (args.get("api_key") or "").strip()
    store = onboard.load_store(store_path())
    if any(e.get("host") == host and int(e.get("port") or onboard.MOONRAKER_PORT) == port for e in store.values()) \
            or any(getattr(link, "host", None) == host and getattr(link, "port", None) == port for link in LINKS.values()):
        raise ToolError("This printer is already added")
    try:
        probed = onboard.probe_moonraker(host, port, api_key)
    except onboard.ProbeError as err:
        raise ToolError(REASONS.get(err.reason, err.reason)) from None
    entry = {"host": host, "port": port, "api_key": api_key, "name": args.get("name").strip(), "model": model}
    if model_from_cfg(model) and (set(probed["limits"]) != {"nozzle_max_c", "bed_max_c"} or not probed["machine"]):
        raise ToolError("Klipper is not ready, so its printer.cfg could not be read: try again with the printer on")
    if probed["limits"]:
        entry["limits"] = probed["limits"]
    if model_from_cfg(model):
        entry["machine"] = probed["machine"]
        if (label := (args.get("label") or "").strip()[:60]):
            entry["label"] = label
    store[alias] = entry
    onboard.save_store(store_path(), store)
    add_link(alias, entry)
    print(f"{alias}: Klipper aggiunta dall'app", file=sys.stderr)
    return as_text({"printer": alias, "model_name": entry.get("label") or onboard.model_name(model)})


def tool_add_printer(args):
    try:
        code = None if args.get("kind") == "klipper" else onboard.clean_code(args.get("access_code"))
        alias = onboard.slug(args.get("name"))
    except ValueError as err:
        raise ToolError(str(err)) from None
    with ADD_LOCK:
        if alias in LINKS or alias in CFG.get("printers", {}):
            raise ToolError(f"The name {args.get('name') or alias} is already used")
        if args.get("kind") == "klipper":
            return add_klipper(args, alias)
        heard = {p["serial"]: p for p in onboard.heard()}
        by_ip = {p["ip"]: p for p in heard.values()}
        seen = heard.get(args.get("serial")) or by_ip.get(args.get("ip"))
        host = args.get("ip") or (seen or {}).get("ip")
        if not host:
            raise ToolError("Printer not found on the network: enter its IP")
        if seen and not onboard.supported(seen["model"]):
            raise ToolError(f"{onboard.model_name(seen['model'])} is not supported yet")
        if (seen or {}).get("serial") in {link.serial for link in LINKS.values()}:
            raise ToolError("This printer is already added")
        probed = checked(host, code)
        if probed["serial"] in {link.serial for link in LINKS.values()}:
            raise ToolError("This printer is already added")
        seen = heard.get(probed["serial"]) or seen or {}
        entry = {"host": host, "serial": probed["serial"], "access_code": code, "name": args.get("name").strip(),
                 "model": seen.get("model") or onboard.model_from_serial(probed["serial"]),
                 "enclosure": bool(args.get("enclosure"))}
        store = onboard.load_store(store_path())
        store[alias] = entry
        onboard.save_store(store_path(), store)
        add_link(alias, entry, probed["der"])
    print(f"{alias}: aggiunta dall'app", file=sys.stderr)
    return as_text({"printer": alias, "model_name": onboard.model_name(entry["model"], entry["enclosure"])})


def app_added(alias):
    store = onboard.load_store(store_path())
    if alias not in store:
        raise ToolError("solo le stampanti aggiunte dall'app si gestiscono da qui")
    return store


def tool_set_access_code(args):
    alias = args["printer"]
    try:
        code = onboard.clean_code(args.get("access_code"))
    except ValueError as err:
        raise ToolError(str(err)) from None
    with ADD_LOCK:
        store = app_added(alias)
        entry = store[alias]
        if onboard.is_klipper(entry.get("model")):
            raise ToolError("Klipper printers have no access code")
        if checked(entry["host"], code)["serial"] != entry["serial"]:
            raise ToolError("a quell'IP ora risponde un'altra stampante")
        entry["access_code"] = code
        onboard.save_store(store_path(), store)
        drop_link(alias)
        add_link(alias, entry)
    return as_text({"ok": True})


def tool_remove_printer(args):
    alias = args["printer"]
    with ADD_LOCK:
        store = app_added(alias)
        del store[alias]
        onboard.save_store(store_path(), store)
        drop_link(alias)
        go2rtc.remove_stream(alias)
        CFG.get("printers", {}).pop(alias, None)
        if HA is not None:  # before the accessories go, so their sensors are cleared too
            HA.remove_alias(alias)
        gone = [a for a in accessories_load() if a["printer"] == alias]
        if gone:
            accessories_save([a for a in accessories_load() if a["printer"] != alias])
            with ACC.lock:
                for a in gone:
                    ACC.states.pop(a["entity_id"], None)
                    ACC.errors.pop(a["id"], None)
        for f in fingerprint_dir().glob(f"{alias}*"):
            if f.name in (alias, f"{alias}-cam", f"{alias}-ftp"):
                f.unlink()
    print(f"{alias}: tolta dall'app", file=sys.stderr)
    return as_text({"ok": True})


def tool_set_ha_share(args):
    """Share a printer with Home Assistant or keep it out (printer Options)."""
    printer_id(args)
    on = args.get("on")
    if type(on) is not bool:
        raise ToolError("on deve essere true o false")
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES (?, 'ha_share', ?)", (args["printer"], "on" if on else "off"))
    if HA is not None:
        HA.apply_share(args["printer"])
    return as_text({"printer": args["printer"], "ha_share": on})


def tool_set_expert(args):
    """Expert mode is opt-in per device: refused while the model has not been tested by hand."""
    printer_id(args)
    enabled = args.get("enabled") is True
    if enabled and not tested_model(args["printer"]):
        raise ToolError("Modalita expert non disponibile: modello non ancora testato")
    return as_text({"expert": enabled})


def tool_camera_urls(args):
    """Where this printer's camera can be watched from: RTSP for Home Assistant."""
    alias = args["printer"]
    printer_id(args)
    host = os.environ.get("PYGMY_PUBLIC_HOST") or request_host()
    user, password = os.environ.get("PYGMY_RTSP_USER"), os.environ.get("PYGMY_RTSP_PASS")
    rtsp = None
    if user and password and host:  # no credentials or no host: nothing a client could open
        rtsp = (f"rtsp://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}"
                f"@{host}:8554/{alias}")
    return as_text({"rtsp": rtsp, "kind": onboard.camera_kind(model_code(alias))})


KINDS = {"heater": ("climate", "controller"), "fan": ("fan",), "light": ("light",), "switch": ("switch",), "dryer": ("dryer",), "power": ("switch",)}
# Copy of HA automation haibos_v2_ams_profile (variables.profiles); keep both aligned.
DRY_PROFILES = (  # (filament, °C, hours, target RH %), first substring match wins
    ("PLA", 55, 6, 35), ("PETG", 65, 12, 30), ("ABS", 65, 4, 30), ("ASA", 65, 4, 25),
    ("HIPS", 60, 4, 25), ("PA", 70, 12, 25), ("NYLON", 70, 12, 25), ("TPU", 55, 8, 30),
)
DRYER_WAITING = "Waiting for Home Assistant: update the Pygmy integration to 0.2.8 if this stays"
DRYER_PARTS = "Pygmy drives only its heater, timer and start switch"
ACC_NEED_INTEGRATION = "Accessories need the Home Assistant integration: set Home Assistant to Integration in Settings"
ACC_NOT_CONNECTED = "Home Assistant isn't connected: pair it in Settings"
ACC_SEEN_S, ACC_COMMAND_S, ACC_LIST_S = 15, 30, 60  # integration poll freshness, command pickup, picker answer age
ACC_PRESETS = (40, 50, 60)


class AccessoryLink:
    """In-memory side of the accessories: what the integration last reported and what the app asked it to do."""

    def __init__(self, clock=time.time):
        self.clock = clock
        self.lock = threading.RLock()
        self.states = {}      # entity_id -> state dict, or None when Home Assistant no longer has it
        self.entities = {}    # domain -> (time, [{"entity_id", "name"[, "device_id"]}]) for the picker
        self.want = set()     # domains the picker waits for
        self.queue = []       # (time, command) not yet delivered
        self.sent = {}        # command id -> (time, command) delivered, no result yet
        self.errors = {}      # accessory id -> last command refusal
        self.seen = None      # time of the last snapshot poll
        self.unit = "°C"

    def post(self, body):
        """Take one POST /ha/accessories body; raise ValueError saying what is wrong with it."""
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        states, entities, results = body.get("states") or {}, body.get("entities") or {}, body.get("results") or []
        if not isinstance(states, dict) or not all(v is None or isinstance(v, dict) for v in states.values()):
            raise ValueError("states must map entity ids to objects or null")
        if not isinstance(entities, dict) or not all(
                isinstance(v, list) and all(isinstance(e, dict) and isinstance(e.get("entity_id"), str) for e in v)
                for v in entities.values()):
            raise ValueError("entities must map domains to lists of {entity_id, name}")
        if not isinstance(results, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in results):
            raise ValueError("results must be a list of {id, error}")
        with self.lock:
            now = self.clock()
            if isinstance(body.get("unit"), str):
                self.unit = body["unit"]
            self.states.update(states)
            for domain, items in entities.items():
                self.entities[domain] = (now, items)
                self.want.discard(domain)
            by_entity = {a["entity_id"]: a["id"] for a in accessories_load()}
            for res in results:
                cmd = self.sent.pop(res["id"], (0, {}))[1]
                if res.get("error") and cmd.get("entity_id") in by_entity:
                    self.errors[by_entity[cmd["entity_id"]]] = f"Home Assistant refused: {res['error']}"

    def expire(self):
        """Commands nobody picked up or answered within 30 s become that accessory's error."""
        with self.lock:
            now = self.clock()
            late = [cmd for t, cmd in self.queue if now - t > ACC_COMMAND_S]
            late += [cmd for t, cmd in self.sent.values() if now - t > ACC_COMMAND_S]
            if not late:
                return
            self.queue = [(t, c) for t, c in self.queue if now - t <= ACC_COMMAND_S]
            self.sent = {k: v for k, v in self.sent.items() if now - v[0] <= ACC_COMMAND_S}
            by_entity = {a["entity_id"]: a["id"] for a in accessories_load()}
            for cmd in late:
                if cmd["entity_id"] in by_entity:
                    self.errors[by_entity[cmd["entity_id"]]] = (
                        f"Home Assistant didn't pick up the command in {ACC_COMMAND_S} s: nothing was resent")


ACC = AccessoryLink()


def accessories_load():
    try:
        row = DB.execute("SELECT value FROM settings WHERE printer='*' AND key='accessories'").fetchone()
        items = json.loads(row[0]) if row else []
    except (AttributeError, sqlite3.Error, ValueError):
        return []
    return [a for a in items if isinstance(a, dict)] if isinstance(items, list) else []


def accessories_save(items):
    with DB:
        DB.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'accessories', ?)", (json.dumps(items),))


def accessories_down():
    """The `accessories` key of a snapshot reply: what to watch, what the picker waits for, commands to run; or None."""
    with ACC.lock:
        ACC.seen = ACC.clock()
        ACC.expire()
        items = accessories_load()
        out = {}
        watch = [a["entity_id"] for a in items if not a.get("device_id") and a["kind"] != "dryer"]
        controllers = [{"entity_id": a["entity_id"], "device_id": a["device_id"]}
                       for a in items if a["kind"] == "heater" and a.get("device_id")]
        dryers = [{"entity_id": a["entity_id"], "device_id": a.get("device_id")} for a in items if a["kind"] == "dryer"]
        for key, value in (("watch", watch), ("controllers", controllers), ("dryers", dryers), ("list", sorted(ACC.want))):
            if value:
                out[key] = value
        if ACC.queue:
            out["commands"] = [cmd for _t, cmd in ACC.queue]
            for t, cmd in ACC.queue:
                ACC.sent[cmd["id"]] = (ACC.clock(), cmd)
            ACC.queue = []
        return out or None


def heater_view(state):
    """One normalized {current, target, min, max, presets, heating} from a climate state or a controller's heater block."""
    state = state or {}
    block = state.get("heater")
    if block is not None:
        view = {"current": block.get("temp"), "target": block.get("target"), "min": block.get("min"),
                "max": block.get("max"), "heating": bool(block.get("heating"))}
        names = [p for p in block.get("presets") or [] if isinstance(p, str)]
    else:
        attrs = state.get("attributes") or {}
        view = {"current": attrs.get("current_temperature"), "target": attrs.get("temperature"),
                "min": attrs.get("min_temp"), "max": attrs.get("max_temp"),
                "heating": state.get("state") not in (None, "off", "unavailable", "unknown")}
        names = []
    low, high = view["min"], view["max"]
    clamped = [min(max(p, low if low is not None else p), high if high is not None else p) for p in ACC_PRESETS]
    view["presets"] = names or list(dict.fromkeys(clamped))
    return view


def dry_profile(material):
    """(filament, °C, hours, RH %) for a loaded filament type, or None when it is not in DRY_PROFILES."""
    text = str(material or "").upper()
    return next((p for p in DRY_PROFILES if p[0] in text), None)


def dryer_suggest(materials, low, high, where=""):
    """{temp, hours, rh, why} for the loaded filaments (lowest-temperature profile wins), or None when unknown or empty."""
    profiles = [dry_profile(m) for m in materials]
    if not profiles or None in profiles:
        return None
    names = [p[0] for p in DRY_PROFILES if p in profiles]
    best = min(profiles, key=lambda p: (p[1], DRY_PROFILES.index(p)))
    temp = best[1]
    if low is not None:
        temp = max(temp, low)
    if high is not None:
        temp = min(temp, high)
    if len(names) == 1:
        why = f"{names[0]} in {where}" if where else names[0]
    else:
        why = f"Mixed {', '.join(names[:-1])} and {names[-1]}: dried at the {best[0]} temperature"
    return {"temp": temp, "hours": best[2], "rh": best[3], "why": why}


def _left_text(seconds):
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    hours, minutes = divmod(max(1, round(seconds / 60)), 60)
    if not hours:
        return f"{minutes} min left"
    return f"{hours} h left" if not minutes else f"{hours} h {minutes} left"


def dryer_bays(state):
    """The bays of a dryer state as normalized views (spec `bays` item); suggest and slot are filled by the caller."""
    block = (state or {}).get("dryer")
    out = []
    unit = ACC.unit
    for raw in (block.get("bays") if isinstance(block, dict) else None) or []:
        if not isinstance(raw, dict) or type(raw.get("bay")) is not int:
            continue
        mode = raw.get("state")
        drying = mode not in (None, "off", "unavailable", "unknown")
        target, humidity, left = raw.get("target"), raw.get("humidity"), raw.get("left_s")
        if mode == "unavailable":
            text = "Unavailable"
        elif drying:
            parts = [f"Drying at {target:g} {unit}" if isinstance(target, (int, float)) else "Drying",
                     _left_text(left), f"{humidity:g} %" if isinstance(humidity, (int, float)) else None]
            text = " · ".join(p for p in parts if p)
        else:
            text = "Off"
        out.append({"bay": raw["bay"], "slot": None, "text": text, "current": raw.get("temp"), "target": target,
                    "min": raw.get("min"), "max": raw.get("max"), "humidity": humidity, "left_s": left, "drying": drying,
                    "has_timer": raw.get("hours_min") is not None and raw.get("hours_max") is not None,
                    "hours_min": raw.get("hours_min"), "hours_max": raw.get("hours_max"), "suggest": None})
    return sorted(out, key=lambda b: b["bay"])


def dryer_text(bays):
    if len(bays) == 1:
        return bays[0]["text"]
    count = sum(1 for b in bays if b["drying"])
    return f"{count} of {len(bays)} bays drying" if count else "Off"


def ams_slots_of(raw, letter):
    """The slots of one AMS unit (by letter) in a printer's raw status, or None when it is not there."""
    for unit in onboard.ams_units((raw or {}).get("ams"), None, (raw or {}).get("ams_exist_bits")):
        if unit["unit"] == letter:
            return unit["slots"]
    return None


def dryer_per_bay(bays):
    """True for a dryer with several bays, or whose only reported bay is not bay 1 (a bay went missing)."""
    return len(bays) > 1 or bool(bays and bays[0]["bay"] != 1)


def dryer_bay_source(slots, bay, per_bay, letter):
    """(loaded filament types, slot name or None, where text) that bay N of a dryer feeds."""
    if per_bay:
        slot = slots[bay - 1] if 0 < bay <= len(slots) else None
        return ([slot["material"]] if slot and not slot["empty"] else []), (slot or {}).get("slot"), f"AMS {letter} slot {bay}"
    return [s["material"] for s in slots if not s["empty"]], None, f"AMS {letter}"


def dryer_fill(acc, bays, raw):
    """Add each bay's slot and drying suggestion from the AMS unit the dryer feeds."""
    slots = ams_slots_of(raw, acc["ams"]) if acc.get("ams") else None
    if slots is None:
        return
    for b in bays:
        mats, slot, where = dryer_bay_source(slots, b["bay"], dryer_per_bay(bays), acc["ams"])
        b["slot"] = slot
        b["suggest"] = dryer_suggest(mats, b["min"], b["max"], where)


def raw_status_of(alias):
    try:
        return read_status(alias)
    except Exception:  # a printer that does not answer: no AMS to suggest from, the card still works
        return {}


def accessory_link_reason():
    """Why accessories cannot talk to Home Assistant right now (mode, or no integration poll for 15 s), or None."""
    if ha_mode() != "integration":
        return ACC_NEED_INTEGRATION
    with ACC.lock:
        if ACC.seen is None or ACC.clock() - ACC.seen > ACC_SEEN_S:
            return ACC_NOT_CONNECTED
    return None


def accessory_reason(acc):
    """Why this accessory cannot be used right now, or None."""
    down = accessory_link_reason()
    if down:
        return down
    with ACC.lock:
        if acc["entity_id"] in ACC.states:
            state = ACC.states[acc["entity_id"]]
            if state is None:
                return f"{acc['name']} is no longer in Home Assistant"
            if state.get("state") == "unavailable":
                return f"{acc['name']} is unavailable in Home Assistant"
            elif acc["kind"] == "dryer" and not isinstance(state.get("dryer"), dict):
                return DRYER_WAITING
        else:
            return DRYER_WAITING if acc["kind"] == "dryer" else \
                "Waiting for Home Assistant: update the Pygmy integration to 0.2.6 if this stays"
    return None


def power_state(alias):
    """'on' or 'off' from the printer's power relay in Home Assistant; 'unknown' without one, or when HA cannot say."""
    acc = next((a for a in accessories_load() if a["kind"] == "power" and a["printer"] == alias), None)
    if acc is None or accessory_link_reason():
        return "unknown"
    ACC.expire()
    with ACC.lock:
        state = (ACC.states.get(acc["entity_id"]) or {}).get("state")
    return state if state in ("on", "off") else "unknown"


def accessory_view(acc, raw=None):
    ACC.expire()
    with ACC.lock:
        state = ACC.states.get(acc["entity_id"])
        error = ACC.errors.get(acc["id"])
        unit = ACC.unit
    attrs = (state or {}).get("attributes") or {}
    view = {"id": acc["id"], "kind": acc["kind"], "name": acc["name"], "entity_id": acc["entity_id"],
            "state": (state or {}).get("state"), "text": "", "current": None, "target": None, "min": None, "max": None,
            "presets": [], "speed": None, "can_speed": False, "reason": accessory_reason(acc), "error": error}
    if acc["kind"] == "dryer":
        bays = dryer_bays(state)
        if bays:
            dryer_fill(acc, bays, raw if raw is not None else raw_status_of(acc["printer"]))
        view.update({"ams": acc.get("ams"), "per_bay": dryer_per_bay(bays), "bays": bays})
        if bays and not (state or {}).get("state") == "unavailable":
            view["text"] = dryer_text(bays)
    if not state:
        return view
    if state.get("state") == "unavailable":
        view["text"] = "Unavailable"
    elif acc["kind"] == "dryer":
        pass
    elif acc["kind"] == "heater":
        heater = heater_view(state)
        view.update({k: heater[k] for k in ("current", "target", "min", "max", "presets")})
        if heater["heating"]:
            view["text"] = f"Heating to {heater['target']:g} {unit}" if heater["target"] is not None else "On"
        else:
            view["text"] = "Off"
    else:
        view["text"] = "On" if state.get("state") == "on" else "Off"
        if acc["kind"] == "fan":
            view["speed"] = attrs.get("percentage")
            view["can_speed"] = bool((attrs.get("supported_features") or 0) & 1)
    return view


def _acc_find(acc_id):
    for acc in accessories_load():
        if acc["id"] == acc_id:
            return acc
    raise ToolError("No such accessory")


def dryer_devices():
    """device_id -> accessory name of every stored filament dryer that has a device."""
    return {a["device_id"]: a["name"] for a in accessories_load() if a.get("kind") == "dryer" and a.get("device_id")}


def ams_link_check(printer, ams, own_id=None):
    """The AMS unit letter a dryer of this printer may feed (None = unlinked); ToolError saying why not."""
    if ams in (None, ""):
        return None
    if not isinstance(ams, str):
        raise ToolError("ams must be an AMS unit like A, or null")
    letter = ams.strip().upper()
    raw = read_status(printer)
    if letter not in [u["unit"] for u in onboard.ams_units(raw.get("ams"), None, raw.get("ams_exist_bits"))]:
        raise ToolError(f"This printer has no AMS {letter}")
    for other in accessories_load():
        if other["kind"] == "dryer" and other["printer"] == printer and other.get("ams") == letter and other["id"] != own_id:
            raise ToolError(f"AMS {letter} is already fed by {other['name']}")
    return letter


def tool_accessory_link(args):
    """Change which AMS unit a filament dryer feeds (null = none)."""
    acc = _acc_find(args.get("id"))
    if acc["kind"] != "dryer":
        raise ToolError(f"{acc['name']} is not a filament dryer")
    letter = ams_link_check(acc["printer"], args.get("ams"), acc["id"])
    acc = {**acc, "ams": letter}
    accessories_save([acc if a["id"] == acc["id"] else a for a in accessories_load()])
    return as_text(accessory_view(acc))


def tool_accessory_entities(args):
    """The Home Assistant entities a picker can offer for a kind; {"waiting": true} until the integration answers."""
    kind = args.get("kind")
    if kind not in KINDS:
        raise ToolError("kind must be one of: " + ", ".join(KINDS))
    down = accessory_link_reason()
    if down:
        raise ToolError(down)
    domains = KINDS[kind]
    with ACC.lock:
        now = ACC.clock()
        stale = [d for d in domains if d not in ACC.entities or now - ACC.entities[d][0] > ACC_LIST_S]
        if stale:
            ACC.want.update(stale)
            return as_text({"waiting": True})
        found = [e for d in domains for e in ACC.entities[d][1]]
    if kind == "dryer":
        found = [{k: v for k, v in e.items() if k != "members"} for e in found]
    else:  # the parts of a dryer device are never offered as a fan, switch, light or heater
        found = [e for e in found if not e.get("device_id") or e["device_id"] not in dryer_devices()]
    if not found:
        raise ToolError("Home Assistant has no climate entities to use as a filament dryer (climate.*)" if kind == "dryer"
                        else f"Home Assistant has no {kind} entities ({', '.join(d + '.*' for d in domains if d != 'controller')})")
    return as_text({"entities": found})


def tool_accessory_add(args):
    kind, entity = args.get("kind"), args.get("entity_id")
    if kind not in KINDS:
        raise ToolError("kind must be one of: " + ", ".join(KINDS))
    if not isinstance(entity, str) or "." not in entity:
        raise ToolError("entity_id must be a Home Assistant entity id like fan.lab")
    if args.get("room") is True:
        owner = "room"
        if kind == "heater":
            raise ToolError("A chamber heater belongs to one printer, not the room: add it from that printer's Options")
        if kind == "dryer":
            raise ToolError("A filament dryer belongs to one printer, not the room: add it from that printer's Options")
        if kind == "power":
            raise ToolError("A printer's power relay belongs to one printer, not the room: add it from that printer's Options")
    else:
        printer_id(args)
        owner = args["printer"]
    if kind == "power" and any(a["kind"] == "power" and a["printer"] == owner for a in accessories_load()):
        raise ToolError(f"{owner} already has a power relay: remove it first")
    domain, device_id, name, members, listed = entity.split(".")[0], None, None, [], False
    held = dryer_devices()
    for stored in accessories_load():
        if kind != "dryer" and stored["kind"] == "dryer" and entity in (stored.get("members") or []):
            raise ToolError(f"{entity} belongs to the filament dryer {stored['name']}: {DRYER_PARTS}")
    with ACC.lock:
        for dom, (_t, found) in ACC.entities.items():
            for item in found:
                if item.get("entity_id") != entity:
                    continue
                if kind != "dryer" and item.get("device_id") in held:
                    raise ToolError(f"{entity} belongs to the filament dryer {held[item['device_id']]}: {DRYER_PARTS}")
                if dom in KINDS[kind]:
                    listed = True
                    name = item.get("name")
                    device_id = item.get("device_id") if dom in ("controller", "dryer") else None
                    members = item.get("members") or [] if dom == "dryer" else []
                    if dom == "controller" and not device_id:
                        raise ToolError(f"{entity} has no device in Home Assistant")
    if kind == "dryer":
        if domain != "climate":
            raise ToolError(f"{entity} is not a climate entity: pick the filament dryer from the list")
        if not listed:
            raise ToolError(f"{entity} is not in Home Assistant's filament dryer list: pick the dryer from the list")
    elif domain not in KINDS[kind] and not device_id:
        raise ToolError(f"{entity} is not a {'/'.join(d for d in KINDS[kind] if d != 'controller')} entity"
                        + (": pick the controller device from the list" if kind == "heater" else ""))
    items = accessories_load()
    for item in items:
        if item["entity_id"] == entity:
            raise ToolError(f"{entity} is already an accessory of {item['printer']}")
        if kind == "dryer" and item["entity_id"] in members:
            raise ToolError(f"{item['entity_id']} on this device is already the accessory {item['name']} "
                            f"of {item['printer']}: remove it first")
    given = args.get("name")
    name = given.strip() if isinstance(given, str) and given.strip() else (name or entity)
    acc = {"id": secrets.token_hex(3), "printer": owner, "kind": kind, "entity_id": entity, "device_id": device_id, "name": name}
    if kind == "dryer":
        acc["ams"] = ams_link_check(owner, args.get("ams"))
        acc["members"] = [m for m in members if isinstance(m, str)]
    accessories_save(items + [acc])
    if owner != "room" and HA is not None:
        HA.refresh_discovery(owner)
    return as_text(accessory_view(acc))


def tool_accessory_rename(args):
    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ToolError("name must not be empty")
    acc = _acc_find(args.get("id"))
    accessories_save([{**a, "name": name.strip()} if a["id"] == acc["id"] else a for a in accessories_load()])
    if acc["printer"] != "room" and HA is not None:
        HA.refresh_discovery(acc["printer"])
    return as_text({"ok": True})


def tool_accessory_remove(args):
    acc = _acc_find(args.get("id"))
    accessories_save([a for a in accessories_load() if a["id"] != acc["id"]])
    with ACC.lock:
        ACC.states.pop(acc["entity_id"], None)
        ACC.errors.pop(acc["id"], None)
    if acc["printer"] != "room" and HA is not None:
        HA.drop_accessory(acc["printer"], acc["id"])
    return as_text({"ok": True})


ACC_ACTIONS = {"heater": ("heat", "off", "preset"), "fan": ("on", "off", "speed"), "light": ("on", "off"), "switch": ("on", "off"), "power": ("on", "off"),
               "dryer": ("dry", "off")}


def _is_number(value):
    return type(value) in (int, float)


def dryer_command_value(acc, action, value):
    """The checked {temp, hours?, bay?, rh?} for a dryer dry/off; ToolError saying why not."""
    name = acc["name"]
    with ACC.lock:
        state = ACC.states.get(acc["entity_id"])
    bays = dryer_bays(state)
    if not bays:
        raise ToolError(accessory_reason(acc) or DRYER_WAITING)
    value = {} if value is None else value
    if not isinstance(value, dict):
        raise ToolError(f"{action} needs a value like {{\"temp\": 55, \"hours\": 6}}")
    per_bay = dryer_per_bay(bays)
    if per_bay and "bay" not in value:
        raise ToolError(f"{name} has bays {bays[0]['bay']}–{bays[-1]['bay']}: say which one")
    number = value.get("bay", 1)
    first, last = bays[0]["bay"], bays[-1]["bay"]
    bay = next((b for b in bays if b["bay"] == number and type(number) is int), None)
    if bay is None:
        raise ToolError(f"{name} has bays {first}–{last}" if per_bay else f"{name} has one bay")
    where = f"{name} bay {number}" if per_bay else name
    out = {"bay": number} if per_bay else {}
    if action == "off":
        return out
    temp, hours, rh = value.get("temp"), value.get("hours"), value.get("rh")
    if temp is None:  # one tap: the suggestion for what the bay feeds
        if not acc.get("ams"):
            raise ToolError(f"{name} feeds no AMS: set the temperature and hours")
        slots = ams_slots_of(read_status(acc["printer"]), acc["ams"])
        if slots is None:
            raise ToolError(f"This printer has no AMS {acc['ams']}")
        if per_bay and not 0 < number <= len(slots):
            raise ToolError(f"AMS {acc['ams']} has no slot {number}")
        mats, _slot, text = dryer_bay_source(slots, number, per_bay, acc["ams"])
        if not mats:
            raise ToolError(f"{text} is empty: nothing to dry")
        found = dryer_suggest(mats, bay["min"], bay["max"], text)
        if found is None:
            raise ToolError(f"No drying profile for {next(m for m in mats if dry_profile(m) is None)}: "
                            "set the temperature and hours")
        temp = found["temp"]
        hours = found["hours"] if hours is None and bay["has_timer"] else hours
        rh = found["rh"] if rh is None else rh
    low, high = bay["min"], bay["max"]
    cap = max(p[1] for p in DRY_PROFILES)
    if not _is_number(temp) or temp != temp or temp in (float("inf"), float("-inf")):
        raise ToolError(f"{where} needs a temperature in {ACC.unit}")
    if (low is not None and temp < low) or (high is not None and temp > high):
        raise ToolError(f"{where} takes {low:g}–{high:g} {ACC.unit}" if None not in (low, high)
                        else f"{where} cannot dry at {temp:g} {ACC.unit}")
    if high is None and temp > cap:
        raise ToolError(f"{where} takes up to {cap} {ACC.unit}")
    out["temp"] = temp
    if hours is not None:
        if not bay["has_timer"]:
            raise ToolError(f"{name} has no timer in Home Assistant: it dries until you press Stop")
        if not _is_number(hours) or not bay["hours_min"] <= hours <= bay["hours_max"]:
            raise ToolError(f"{where}'s timer takes {bay['hours_min']:g}–{bay['hours_max']:g} h")
        out["hours"] = hours
    if rh is not None:
        if type(rh) is not int or not 0 <= rh <= 100:
            raise ToolError(f"{where}'s target humidity takes 0–100 %")
        out["rh"] = rh
    return out


def tool_accessory_command(args):
    acc = _acc_find(args.get("id"))
    action, value = args.get("action"), args.get("value")
    down = accessory_link_reason()
    if down:
        raise ToolError(down)
    if action not in ACC_ACTIONS[acc["kind"]]:
        raise ToolError(f"{acc['name']} takes: {', '.join(ACC_ACTIONS[acc['kind']])}")
    if acc["kind"] == "dryer":
        value = dryer_command_value(acc, action, value)
    if action in ("heat", "speed"):
        if type(value) not in (int, float):
            raise ToolError(f"{action} needs a number")
    if action == "heat":
        with ACC.lock:
            view = heater_view(ACC.states.get(acc["entity_id"]))
        low, high = view["min"], view["max"]
        if (low is not None and value < low) or (high is not None and value > high):
            raise ToolError(f"{acc['name']} takes {low:g}–{high:g} {ACC.unit}" if None not in (low, high)
                            else f"{acc['name']} cannot heat to {value:g} {ACC.unit}")
    if action == "speed" and not 0 <= value <= 100:
        raise ToolError(f"{acc['name']} takes a speed of 0–100")
    if action == "preset":
        if not acc.get("device_id"):
            raise ToolError(f"{acc['name']} has no presets")
        with ACC.lock:
            names = heater_view(ACC.states.get(acc["entity_id"]))["presets"]
        if value not in names:
            raise ToolError(f"{acc['name']} has no preset {value}: " + ", ".join(map(str, names)))
    cmd = {"id": secrets.token_hex(3), "entity_id": acc["entity_id"], "action": action}
    if action in ("heat", "speed", "preset") or acc["kind"] == "dryer":
        cmd["value"] = value
    with ACC.lock:
        ACC.errors.pop(acc["id"], None)
        ACC.queue.append((ACC.clock(), cmd))
    return as_text({"ok": True, "id": cmd["id"]})


def accessories_status(alias, raw=None):
    """This printer's accessories and the room devices, for status."""
    items = accessories_load()
    return ([accessory_view(a, raw) for a in items if a["printer"] == alias],
            [accessory_view(a) for a in items if a["printer"] == "room"])


def ha_snapshot(since):
    """The HA topic store for the integration: everything (since < 0) or what changed after `since`."""
    configs, states = {}, {}
    with HA._lock:
        seq = HA.seq
        for topic, payload in HA.store.items():
            changed = HA.changed.get(topic, 0)
            if since >= 0 and changed <= since:
                continue
            if payload is None:
                if since < 0:
                    continue
                value = None
            elif isinstance(payload, bytes):
                value = f"photo:{changed}"  # the JPEG is fetched from /ha/photo/<alias>
            else:
                value = payload
            if topic.endswith("/config"):
                try:
                    configs[topic] = None if value is None else json.loads(value)
                except ValueError:
                    continue
            else:
                states[topic] = value
    live = {}
    for alias in CFG["printers"]:
        if not ha_shared(alias):
            continue
        try:
            rtsp = json.loads(tool_camera_urls({"printer": alias})[0]["text"])["rtsp"]
        except Exception as err:  # one printer's camera must not sink the whole snapshot
            print(f"ha: no live view for {alias}: {err}", file=sys.stderr, flush=True)
            continue
        if rtsp:
            live[alias] = {"stream_source": rtsp, "name": HA.names.get(alias) or alias}
    result = {"epoch": HA.epoch, "seq": seq, "instance": instance_id(), "configs": configs, "states": states, "live": live}
    down = accessories_down()
    if down:
        result["accessories"] = down
    return result


def tool_camera_webrtc(args):
    """The answer SDP for the app's live view, from go2rtc."""
    printer_id(args)
    alias = args["printer"]
    if onboard.camera_kind(model_code(alias)) != "rtsp":
        raise ToolError("This printer has no video stream")
    offer = args.get("offer")
    if not isinstance(offer, str) or not offer:
        raise ToolError("Missing offer")
    try:
        return as_text({"answer": go2rtc.webrtc_answer(alias, offer)})
    except Exception:  # go2rtc down or refusing: the app falls back to JPEG
        raise ToolError("Video stream unavailable") from None


# Never in tools/list; call_tool reaches them only with the app header (agents never handle access codes).
APP_TOOLS = {
    "discover_printers": (tool_discover_printers, "", {}, True),
    "plate_preview": (tool_plate_preview, "Miniatura di un piatto di un progetto multi-piatto.",
                      {"type": "object", "properties": {"id": {"type": "integer"}, "plate": {"type": "integer"}},
                       "required": ["id", "plate"]}, True),
    "file_preview": (tool_file_preview, "Anteprima della piastra affettata di un file.",
                     {"type": "object", "properties": {"file_id": {"type": "integer"}},
                      "required": ["file_id"]}, True),
    "printer_file_thumb": (tool_printer_file_thumb, "Plate picture of a file in the Files popup.",
                           {"type": "object", "properties": {"printer": {"type": "string"}, "path": {"type": "string"},
                                                             "file_id": {"type": "integer"}}, "required": ["printer"]}, False),
    "print_preview": (tool_print_preview, "Immagine del lavoro in stampa.", {}, True),
    "add_printer": (tool_add_printer, "", {}, True),
    "identify_printer": (tool_identify_printer, "", {}, True),
    "rename_printer": (tool_rename_printer, "", {}, True),
    "orca_profiles": (tool_orca_profiles, "", {}, True),
    "orca_cloud": (tool_orca_cloud, "", {}, True),
    "studio_presets": (tool_studio_presets, "", {}, True),
    "set_access_code": (tool_set_access_code, "", {}, True),
    "remove_printer": (tool_remove_printer, "", {}, True),
    "set_expert": (tool_set_expert, "", {}, True),
    "set_ha_share": (tool_set_ha_share, "", {}, True),
    "set_auto_off": (tool_set_auto_off, "", {}, True),
    "accessory_entities": (tool_accessory_entities, "", {"required": []}, True),
    "accessory_add": (tool_accessory_add, "", {"required": []}, True),
    "accessory_rename": (tool_accessory_rename, "", {"required": []}, True),
    "accessory_remove": (tool_accessory_remove, "", {"required": []}, True),
    "accessory_link": (tool_accessory_link, "", {"required": []}, True),
    "accessory_command": (tool_accessory_command, "", {"required": []}, True),
    "camera_urls": (tool_camera_urls, "", {}, True),
    "camera_webrtc": (tool_camera_webrtc, "", {}, True),
    "ams_dry": (tool_ams_dry, "", {}, True),
    **{name: (lambda args, name=name: tool_notify(name, args), "", {}, True)
       for name in ("notify_get", "notify_set", "push_subscribe", "push_remove", "notify_test")},
    "ha_mqtt_get": (lambda args: as_text(ha_mqtt_get()), "", {}, True),
    "ha_mqtt_set": (lambda args: as_text(ha_mqtt_set(args)), "", {}, True),
    "pair_requests": (tool_pair_requests, "", {"required": []}, True),
    "pair_answer": (tool_pair_answer, "", {"required": []}, True),
    **{name: (lambda args, name=name: tool_devices(name, args), "", {}, True)
       for name in ("device_list", "device_add", "device_remove", "device_cancel")},
}


class StreamOnlyHandler(Handler):
    """The LAN listener: /stream/ and nothing else, so no bearer-protected route is exposed there."""

    def do_GET(self):
        if self.path.startswith("/obico/"):
            # The one-shot nonce is the credential: Obico fetches each frame once, within FRAME_TTL_S.
            self.close_connection = True
            jpeg = spaghetti.pop(self.path[len("/obico/"):].removesuffix(".jpg"))
            return self.send_bytes("image/jpeg", jpeg) if jpeg else self.reply(404)
        if not self.path.startswith("/stream/"):
            self.close_connection = True
            return self.reply(404)
        return super().do_GET()

    def do_POST(self):
        self.close_connection = True
        self.reply(404)

    do_PUT = do_DELETE = do_POST


def main():
    env = os.environ
    tokens = parse_pairs(env["PYGMY_MCP_TOKENS"])
    if any(len(token) < 32 for token in tokens.values()):
        sys.exit("PYGMY_MCP_TOKENS: ogni token deve avere almeno 32 caratteri")
    bind, port = env["PYGMY_MCP_BIND"], int(env.get("PYGMY_MCP_PORT", "8765"))
    CFG.update(
        printers={},
        tokens=tokens,
        control=env.get("PYGMY_MCP_CONTROL") == "1",
        port=port,
        public_url=env_public_url(env),
        local_url=f"http://{bind}:{port}",
        orca_wake_url=env.get("PYGMY_ORCA_WAKE_URL"),
        orca_wake_token=env.get("PYGMY_ORCA_WAKE_TOKEN", ""),
        stream_token=env.get("PYGMY_STREAM_TOKEN", ""),
        loopback_port=int(env.get("PYGMY_LOOPBACK_PORT", "8767")),
        obico_url=env.get("PYGMY_OBICO_URL", ""),
        obico_token=env.get("PYGMY_OBICO_TOKEN", ""),
        obico_sensitivity=env.get("PYGMY_OBICO_SENSITIVITY", "medium"),
        obico_interval_s=float(env.get("PYGMY_OBICO_INTERVAL_S", "10")),
        # Where Obico fetches each frame from. Docker: its own container reaches the host as host.docker.internal.
        obico_frame_base=env.get("PYGMY_OBICO_FRAME_BASE") or f"http://{env.get('PYGMY_LAN_BIND')}:{env.get('PYGMY_LAN_PORT', '8766')}",
    )
    if CFG["control"]:
        CFG["profiles"] = env["PYGMY_MCP_PROFILES"]
        # STATE_DIRECTORY comes from StateDirectory= in the systemd unit.
        global DB_PATH
        DB_PATH = str(Path(env["STATE_DIRECTORY"]) / "state.db")
        open_db(DB_PATH)
        library.setup(env.get("PYGMY_FILES_DIR") or str(Path(env["STATE_DIRECTORY"]) / "files"))
        migrate_blobs()
    start_links()
    threading.Thread(target=keep_streams, daemon=True).start()
    if DB is not None:
        threading.Thread(target=watch_plates, daemon=True).start()
        threading.Thread(target=watch_power, daemon=True).start()
    global SPAGHETTI_RUNNING
    if CFG["obico_url"] and env.get("PYGMY_LAN_BIND"):
        threading.Thread(target=watch_spaghetti, daemon=True).start()
        SPAGHETTI_RUNNING = True
    else:
        print("spaghetti detection is NOT running: set PYGMY_OBICO_URL and PYGMY_LAN_BIND", file=sys.stderr, flush=True)
    start_ha()
    start_notify()
    threading.Thread(target=onboard.keep_listening, daemon=True).start()
    threading.Thread(target=keep_scanning_klipper, daemon=True).start()
    threading.Thread(target=watch_profiles, daemon=True).start()
    threading.Thread(target=watch_orca_cloud, daemon=True).start()
    slicer.setup(env.get("PYGMY_SLICER_URL"), env.get("PYGMY_SLICER_SECRET"))
    fetch.setup_thingiverse(env.get("PYGMY_THINGIVERSE_TOKEN"))
    if slicer.configured():
        threading.Thread(target=slice_worker, daemon=True).start()
    # No default bind address: this must be the Tailscale IP, never a wildcard by accident.
    if env.get("PYGMY_LAN_BIND"):
        # Home network listener for Home Assistant: camera stream only, firewalled to HA's address in the CT.
        lan = ThreadingHTTPServer((env["PYGMY_LAN_BIND"], int(env.get("PYGMY_LAN_PORT", "8766"))), StreamOnlyHandler)
        threading.Thread(target=lan.serve_forever, daemon=True).start()
    try:  # go2rtc runs on this host and reads the /stream/ source on loopback, whatever the Tailscale bind is.
        local = ThreadingHTTPServer(("127.0.0.1", CFG["loopback_port"]), StreamOnlyHandler)
        threading.Thread(target=local.serve_forever, daemon=True).start()
    except OSError as err:  # already covered by the main bind (0.0.0.0)
        print(f"loopback listener: {err}", file=sys.stderr, flush=True)
    ThreadingHTTPServer((bind, port), Handler).serve_forever()


if __name__ == "__main__":
    main()
