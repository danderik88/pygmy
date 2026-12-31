"""Files and jobs: what Pygmy printed (the history), the files on each printer, pictures of files and plates, and the objects of the running print.

Nothing here may take `app.command_lock`: `prepare_skip_objects` reads the objects before it takes it, `execute` and the confirms while
holding it. The FTPS reads take `ftps_lock(app, alias)`, one session at a time per printer.
"""
import base64
import hashlib
import io
import json
import re
import sys
import threading
import time
import traceback
import urllib.error
import zipfile
from pathlib import Path

import ftps
import library
import onboard
from core.lookup import link_of, printer_id
from core.registry import Registry
from core.schema import as_text, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from printer_link import check_fingerprint
from threemf import (
    OBJECTS_MISMATCH, ObjectsMismatch, _bbox_objects, _objects_note, _thumb_of_3mf, _with_printer_ids, objects_of_3mf, plate_map, plate_png,
    sliced_plate,
)
from tools.printers import app_names_models, store_path

registry = Registry()


# --- Print history ---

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


def record_print(app, printer, name, file_id):
    """Remember a print Pygmy started; the result is filled in when the printer reports the end.

    Older open rows are retired with an unknown result: they can never take a later print's end.
    """
    with app.db:
        app.db.execute("UPDATE prints SET closed=1 WHERE printer=? AND closed=0", (printer,))
        cur = app.db.execute("INSERT INTO prints (printer, name, source, file_id, started, result, closed) VALUES (?,?,?,?,?,NULL,0)",
                             (printer, name, "pygmy", None if file_id is None else str(file_id), time.time()))
    return cur.lastrowid


def finish_print(app, printer, result, name):
    """Close the newest open row of this printer that is the job which ended; no match, no change."""
    if not name:
        return
    with app.db:
        for row_id, row_name in app.db.execute("SELECT id, name FROM prints WHERE printer=? AND closed=0 ORDER BY id DESC",
                                               (printer,)).fetchall():
            if _job_key(row_name) == _job_key(name):
                app.db.execute("UPDATE prints SET result=?, closed=1 WHERE id=?", (result, row_id))
                return


def print_history(app, printer, limit):
    rows = app.db.execute("SELECT name, started, result, file_id FROM prints WHERE printer=? ORDER BY id DESC LIMIT ?",
                          (printer, limit)).fetchall()
    return [dict(zip(("name", "started", "result", "file_id"), r)) for r in rows]


def reachable_file_ids(app):
    """The library files a reprint can reach: the newest row per (printer, job) within each printer's newest 500, as integers."""
    out = set()
    for (printer,) in app.db.execute("SELECT DISTINCT printer FROM prints").fetchall():
        seen = set()
        for h in print_history(app, printer, 500):  # newest first
            key = _job_key(h["name"])
            if key in seen:
                continue
            seen.add(key)
            try:
                out.add(int(h["file_id"]))
            except (TypeError, ValueError):
                pass
    return out


def history_file_ids(app):
    if app.db is None:
        return set()
    return {r[0] for r in app.db.execute("SELECT DISTINCT file_id FROM prints WHERE file_id IS NOT NULL").fetchall()}


def history_file_ints(app):
    """history_file_ids as the integers the library names its files by; a non-numeric id is skipped."""
    out = set()
    for i in history_file_ids(app):
        try:
            out.add(int(i))
        except ValueError:
            pass
    return out


# --- The files on a printer, read in the background ---

FTPS_WAIT = 15  # seconds a reprint download waits for the printer's FTPS lock
PF_DEAD = 120  # seconds after which a read that has not returned is treated as dead and a new one may start
PF_TTL = 60  # seconds a listing counts as fresh; a stale one is still served while it refreshes


def ftps_lock(app, alias):
    with app.ftps_guard:
        return app.ftps_locks.setdefault(alias, threading.Lock())


def PF_SPAWN(fn):  # noqa: N802 - a seam: tests run the read when they choose
    thread = threading.Thread(target=fn, name="printer-files", daemon=True)
    thread.start()
    return thread


def invalidate_printer_files(app, printer):
    """The next printer_files call refreshes (it still serves the old listing meanwhile); a read already running does not count."""
    with app.pf_lock:
        cached = app.printer_files.get(printer)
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


def _refresh_printer_files(app, alias, gen, run):
    files = error = None
    try:
        link = link_of(app.links, alias)
        if isinstance(link, MoonrakerLink):
            files = _read_klipper_files(link)
        else:
            with ftps_lock(app, alias):
                files = _read_bambu_files(link, alias)
    except (ToolError, ftps.FtpError) as err:
        error = str(err) or type(err).__name__
    except Exception as err:  # The thread must always end; the page says only that and the class, the traceback goes to the log.
        traceback.print_exc()
        error = f"unexpected error ({type(err).__name__})"
    with app.pf_lock:
        cached = app.printer_files.get(alias)
        if cached is None or cached.get("run") != run:
            return  # The printer was removed, or this read was given up as dead and a newer one owns the entry.
        cached["running"] = False
        cached["error"] = error
        if files is not None:
            cached["files"] = files
        cached["at"] = time.time() if cached["gen"] == gen else 0


def _printer_files_state(app, alias):
    """(listing or None, error or None, reading); starts a background read when the listing is missing or stale."""
    with app.pf_lock:
        cached = app.printer_files.setdefault(alias, {"files": None, "error": None, "at": 0, "gen": 0, "running": False,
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
            PF_SPAWN(lambda: _refresh_printer_files(app, alias, gen, run))
        except Exception:  # No thread: say so; the next call tries again.
            traceback.print_exc()
            with app.pf_lock:
                if cached["run"] == run:
                    cached["running"] = False
            return state[0], "could not start a background read", False
    return state


@registry.tool("printer_files",
               "The printer's recent files, newest first, with the result of the last print of each and whether the file is still on the printer. limit defaults to 5, 0 lists all. note explains a listing that is still being read or could not be read.",
               optional_props((), limit={"type": "integer", "description": "How many files, default 5; 0 = all"}))
def tool_printer_files(app, args):
    """A printer's recent files, newest first: its own listing merged with what Pygmy printed there."""
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    limit = args.get("limit", 5)
    if type(limit) is not int or limit < 0:
        raise ToolError("limit must be a whole number, 0 or more (0 lists everything)")
    name = app_names_models(app)[0].get(alias, alias)
    listing, error, reading = _printer_files_state(app, alias)
    note = f"Could not read the files on {name}: {error}" if error else (
        f"Reading the files on {name}\u2026" if listing is None and reading else None)
    merged = {}
    for f in listing or []:
        mine = merged.get(_job_key(f["name"]))
        if mine is None or f["when"] > mine["when"]:
            merged[_job_key(f["name"])] = {**f, "file_id": None}
    seen = set()
    for h in print_history(app, alias, 500):  # newest first: the first row of a name is its latest run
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


# --- Pictures of files and plates ---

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


@registry.tool("printer_file_thumb",
               "Plate picture of a file in the Files popup.",
               {"type": "object", "properties": {"printer": {"type": "string"}, "path": {"type": "string"}, "file_id": {"type": "integer"}}, "required": ["printer"]},
               app_only=True)
def tool_printer_file_thumb(app, args):
    """Plate picture of one file in the Files popup: from the printer, else from Pygmy's copy. Never raises for a missing picture."""
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    path, file_id = args.get("path"), args.get("file_id")
    if file_id is not None:
        if type(file_id) is not int:
            raise ToolError("No such file")
        key = f"{alias}\0lib\0{file_id}\0{THUMB_V}"
    elif isinstance(path, str) and path.strip() and not any(ord(c) < 32 for c in path):
        listing = (app.printer_files.get(alias) or {}).get("files") or []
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
    name = app_names_models(app)[0].get(alias, alias)
    png = note = None
    try:
        if file_id is not None:
            png = _thumb_of_3mf(library.read(file_id))
        else:
            link = link_of(app.links, alias)
            if isinstance(link, MoonrakerLink):
                raw = link.thumbnail(path)
                png = base64.b64encode(raw).decode() if raw else None
            else:
                pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
                lock = ftps_lock(app, alias)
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


@registry.tool("plate_preview",
               "Miniatura di un piatto di un progetto multi-piatto.",
               {"type": "object", "properties": {"id": {"type": "integer"}, "plate": {"type": "integer"}}, "required": ["id", "plate"]},
               control=True, app_only=True)
def tool_plate_preview(app, args):
    """Thumbnail of one plate of a draft project, for the plate picker."""
    rid, n = args.get("id"), args.get("plate")
    if type(rid) is not int or type(n) is not int:
        raise ToolError("No such plate")
    row = app.db.execute("SELECT m.data, r.facts FROM models m JOIN print_requests r ON r.id=m.request_id WHERE m.request_id=?",
                         (rid,)).fetchone()
    if row is None:
        raise ToolError("No such plate")
    info = {p.get("n"): p for p in (json.loads(row[1]) if row[1] else {}).get("plate_info") or []}
    path = (info.get(n) or {}).get("thumb") or f"Metadata/plate_{n}.png"
    return as_text({"png": plate_png(row[0], path)})


@registry.tool("file_preview",
               "Anteprima della piastra affettata di un file.",
               {"type": "object", "properties": {"file_id": {"type": "integer"}}, "required": ["file_id"]},
               control=True, app_only=True)
def tool_file_preview(app, args):
    """The sliced plate image inside a stored .gcode.3mf, for the app before printing."""
    file_id = args.get("file_id")
    if type(file_id) is not int:
        raise ToolError("No such file")
    try:
        data = library.read(file_id)
    except OSError:
        raise ToolError("No such file") from None
    return as_text({"png": plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", any_plate=True)})


# --- The print running now: its file, objects and picture ---

def _job_stem(name):
    """A job name without the extensions Moonraker and the printer add, case-insensitive."""
    return re.sub(r"\.gcode\.3mf$|\.3mf$|\.gcode$", "", name or "", flags=re.IGNORECASE).lower()


def _job_library_file(app, alias, job):
    """The stored 3MF of the print running now when Pygmy started it (bytes), else None.

    A print request names its plates; a start straight from prepare/confirm_print_start (app, agent) has only
    its prints row."""
    if not job:
        return None
    candidates = []
    row = app.db.execute("SELECT file_id, plates, file_name FROM print_requests "
                         "WHERE printer=? AND status='started' ORDER BY id DESC LIMIT 1", (alias,)).fetchone()
    if row is not None:
        file_id, plates, file_name = row
        candidates += [(fid, file_name) for fid in (json.loads(plates) if plates else ([file_id] if file_id is not None else []))]
    row = app.db.execute("SELECT file_id, name FROM prints WHERE printer=? AND closed=0 AND file_id IS NOT NULL "
                         "ORDER BY id DESC LIMIT 1", (alias,)).fetchone()
    if row is not None and str(row[0]).isdigit():
        candidates.append((int(row[0]), row[1]))
    for fid, file_name in candidates:
        up = app.db.execute("SELECT name FROM uploads WHERE file_id=?", (fid,)).fetchone()
        if _job_stem(up[0] if up else file_name) != _job_stem(job):
            continue
        try:
            return library.read(fid)
        except OSError:
            continue
    return None


def bambu_preview(app, alias, job):
    """The plate image Pygmy stored for this job, if Pygmy started the print that is running; else None."""
    data = _job_library_file(app, alias, job)
    return None if data is None else _thumb_of_3mf(data)


class UnreadableCopy(Exception):
    """The printer sent bytes that are not a 3MF (a real A1 answers some files with zeros)."""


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


def bambu_objects(app, alias, job):
    """(objects, png, note) of the Bambu job printing now: Pygmy's library copy first, else a partial read of the printer's file.

    Cached per (printer, job); a read that failed is not cached."""
    key = (alias, job)
    if key in app.objects_cache:
        return app.objects_cache[key]
    pretty = app_names_models(app)[0].get(alias, alias)
    try:
        data = _job_library_file(app, alias, job)
        if data is not None:
            objects, png = objects_of_3mf(data)
        else:
            objects, png = _objects_from_job_file(app, alias, job, pretty)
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
    app.objects_cache[key] = result
    return result


def _objects_from_job_file(app, alias, job, pretty):
    """Objects of the job's file on the printer, under its FTPS lock; ftps.NotFoundError when it is nowhere."""
    link = link_of(app.links, alias)
    pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-ftp", der)  # noqa: E731
    names = (f"{job}.gcode.3mf", f"{job}.3mf")
    listing, _error, _reading = _printer_files_state(app, alias)
    if listing is not None:
        paths = [f["path"] for f in listing if f["name"] in names and f.get("path") and f.get("on_printer")]
    else:  # no listing yet: ask the printer for the file itself
        paths = [p for n in names for p in (n, f"cache/{n}")]
    lock = ftps_lock(app, alias)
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


def forget_objects(app, alias):
    """Drop the object list and the skipped ids of a printer: a new print run starts from zero (a reprint keeps the job name)."""
    for store in (app.objects_cache, app.skipped):
        for key in [k for k in list(store) if k[0] == alias]:
            store.pop(key, None)


def read_objects(app, alias, link, snapshot, pretty, with_image=True):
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
            objects, png, note = bambu_objects(app, alias, job)
            gone = set(app.skipped.get((alias, job), ())) | {str(int(i)) for i in snapshot.get("s_obj") or []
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


@registry.tool("print_objects",
               "Oggetti della stampa in corso: id, nome, posizione sul piatto, se gia' saltati, con la foto del piatto. Da usare prima di prepare_skip_objects. note spiega perche' l'elenco e' vuoto.",
               schema())
def tool_print_objects(app, args):
    """Objects of the print running now (id, label, footprint, skipped), with the plate picture. Never raises for a missing list."""
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    link = link_of(app.links, alias)
    pretty = app_names_models(app)[0].get(alias, alias)
    snapshot = link.snapshot()
    if snapshot.get("state") not in ("RUNNING", "PAUSE"):
        forget_objects(app, alias)  # no print running: whatever was cached belongs to a finished run
    job = snapshot.get("subtask_name")
    for store in (app.objects_cache, app.skipped):
        for key in [k for k in list(store) if k[0] == alias and k[1] != job]:
            store.pop(key, None)  # the job changed
    objects, png, note = read_objects(app, alias, link, snapshot, pretty)
    objects, plate = plate_map(objects, bed_of_printer(alias, link, snapshot) if objects else None)
    return as_text({"objects": objects, "plate": plate, "image": png, "note": note})


@registry.tool("print_preview", "Immagine del lavoro in stampa.", control=True, app_only=True)
def tool_print_preview(app, args):
    """Image of the job printing now, for the Status tab's second page; None when nothing is printing."""
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    link = link_of(app.links, alias)
    snapshot = link.snapshot()
    job = snapshot.get("subtask_name")
    if snapshot.get("state") not in ("RUNNING", "PAUSE") or not job:
        return as_text({"png": None, "name": None})
    cached = app.previews.get((alias, job))
    if cached:
        return as_text(cached)
    if isinstance(link, MoonrakerLink):
        with link.lock:
            filename = (link.raw.get("print_stats") or {}).get("filename")
        thumb = link.thumbnail(filename) if filename else None
        png = base64.b64encode(thumb).decode() if thumb else None
    else:
        png = bambu_preview(app, alias, job)
    result = {"png": png, "name": job}
    if png:
        if len(app.previews) > 200:  # ponytail: one entry per job, cleared wholesale; a real cache if it ever matters
            app.previews.clear()
        app.previews[(alias, job)] = result
    return as_text(result)
