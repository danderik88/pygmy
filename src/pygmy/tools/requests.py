"""Print requests: a link or a model waits as a row, gets sliced, and becomes files ready to print and queued.

A request is sliced by Orca-Cad (engine "orca", woken by `wake_orca`) or by this server's worker (engine "server").
Raw G-code and `recheck` are here too.
"""
import json
import re
import sys
import threading
import time
import traceback
import urllib.error
import urllib.request
from pathlib import Path

import fetch
import library
import onboard
import preview
import slicer
from core import commands
from core.lookup import link_of, printer_id, read_status
from core.registry import Registry
from core.schema import CONFIRM_RULE, KEY, TOKEN, as_text, image_content, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from motion import parked
from threemf import inspect_3mf
from tools.camera import plate_shot
from tools.filament import catalog_name, plate_type, slot_filament, slot_index, stored_spool
from tools.files import reachable_file_ids
from tools.orca import USER_SPOOL, apply_default_process, cfg_machine_of, cfg_nozzle, user_presets_for
from tools.printers import app_names_models

registry = Registry()


# --- Ready files and the queue of each printer ---

@registry.tool("ready_files",
               "File affettati nella cartella di Pygmy, i piu recenti prima, pronti per prepare_print_start.",
               schema())
def tool_ready_files(app, args):
    printer_id(app.cfg["printers"], args)
    rows = app.db.execute("SELECT file_id, name, model, nozzle, filament, time_s, weight_g, plate FROM uploads ORDER BY file_id DESC").fetchall()
    keys = ("file_id", "name", "model", "nozzle", "filament", "time_s", "weight_g", "plate")
    return as_text({"files": [dict(zip(keys, row)) for row in rows if library.exists(row[0])]})


def upload_file(app, name, data):
    if not re.fullmatch(r"[\w.-]{1,120}\.gcode\.3mf", name):
        raise ToolError("Invalid file name: use letters, numbers, . _ - and end with .gcode.3mf")
    facts = inspect_3mf(data)
    with app.db:
        app.db.execute("INSERT OR IGNORE INTO settings (printer, key, value) SELECT '', 'file_seq', COALESCE(MAX(file_id), 0) FROM uploads")
        file_id = int(app.db.execute("SELECT value FROM settings WHERE printer='' AND key='file_seq'").fetchone()[0]) + 1
        app.db.execute("UPDATE settings SET value=? WHERE printer='' AND key='file_seq'", (file_id,))
    try:
        library.save(file_id, data)
    except OSError:
        raise ToolError("Could not save the file on the server") from None
    with app.db:
        app.db.execute(
            "INSERT INTO uploads (file_id, name, model, nozzle, filament, time_s, weight_g, plate) VALUES (?,?,?,?,?,?,?,?)",
            (file_id, name, facts["model"], facts["nozzle"], facts["filament"], facts["time_s"], facts["weight_g"], facts["plate"]),
        )
    ids_newest_first = [r[0] for r in app.db.execute("SELECT file_id FROM uploads ORDER BY file_id DESC").fetchall()]
    pruned = library.prune(ids_newest_first, keep=queued_file_ids(app) | reachable_file_ids(app))
    if pruned:
        marks = ",".join("?" * len(pruned))
        with app.db:
            app.db.execute(f"DELETE FROM uploads WHERE file_id IN ({marks})", pruned)
    return {"file_id": file_id, "name": name, **facts}


def queued_file_ids(app):
    if app.db is None:
        return set()
    return {r[0] for r in app.db.execute("SELECT DISTINCT file_id FROM queue").fetchall()}


def pop_queued(app, alias, file_id):
    """A print starting from the queue drops its oldest entry; the file stays."""
    with app.db:
        row = app.db.execute("SELECT id FROM queue WHERE printer=? AND file_id=? ORDER BY id", (alias, file_id)).fetchone()
        if row:
            app.db.execute("DELETE FROM queue WHERE id=?", (row[0],))


@registry.tool("queue_add",
               "Mette un file in coda per questa stampante. own=true: la voce possiede il file e quando viene rimossa senza altre voci il file viene eliminato.",
               optional_props(("file_id",), own={"type": "boolean"}),
               control=True)
def tool_queue_add(app, args):
    printer_id(app.cfg["printers"], args)
    file_id = args.get("file_id")
    own = args.get("own", False)
    if type(file_id) is not int:
        raise ToolError("file_id must be an integer")
    if type(own) is not bool:
        raise ToolError("own must be true or false")
    if app.db.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None or not library.exists(file_id):
        raise ToolError("File not found")
    with app.db:
        cur = app.db.execute("INSERT INTO queue (printer, file_id, own, created) VALUES (?,?,?,?)",
                             (args["printer"], file_id, 1 if own else 0, time.time()))
    return as_text({"id": cur.lastrowid})


@registry.tool("queue_remove",
               "Rimuove una voce dalla coda. Se own e nessun altro uso del file, elimina anche il file.",
               schema(id={"type": "integer"}),
               control=True)
def tool_queue_remove(app, args):
    printer_id(app.cfg["printers"], args)
    qid = args.get("id")
    if type(qid) is not int:
        raise ToolError("id must be an integer")
    with app.db:
        row = app.db.execute("SELECT file_id, own FROM queue WHERE id=? AND printer=?", (qid, args["printer"])).fetchone()
        # The DELETE decides: of two devices removing the same entry only one deletes a row.
        if row is None or not app.db.execute("DELETE FROM queue WHERE id=?", (qid,)).rowcount:
            raise ToolError("Already removed")
        file_id, own = row
        left = app.db.execute("SELECT COUNT(*) FROM queue WHERE file_id=?", (file_id,)).fetchone()[0]
    if own and left == 0:
        with app.db:
            app.db.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))
        library.remove(file_id)
    return as_text({"removed": qid})


@registry.tool("queue_list", "Coda di questa stampante, la piu' vecchia prima.", schema())
def tool_queue_list(app, args):
    printer_id(app.cfg["printers"], args)
    rows = app.db.execute(
        "SELECT q.id, q.file_id, u.name, u.time_s, u.weight_g, u.filament, u.plate, q.created "
        "FROM queue q JOIN uploads u ON u.file_id=q.file_id "
        "WHERE q.printer=? ORDER BY q.id", (args["printer"],)).fetchall()
    keys = ("id", "file_id", "name", "time_s", "weight_g", "filament", "plate", "created")
    jobs = [dict(zip(keys, row)) for row in rows if library.exists(row[1])]
    gone = [row[0] for row in rows if not library.exists(row[1])]
    if gone:  # a file removed outside Pygmy: its entries go, so prune and the queue stay honest
        with app.db:
            app.db.execute(f"DELETE FROM queue WHERE id IN ({','.join('?' * len(gone))})", gone)
    return as_text({"jobs": jobs})


@registry.tool("delete_file", "Elimina un file pronto da stampare.", schema(file_id={"type": "integer"}), control=True)
def tool_delete_file(app, args):
    printer_id(app.cfg["printers"], args)
    file_id = args.get("file_id")
    if type(file_id) is not int:
        raise ToolError("file_id must be an integer")
    with app.db:
        if app.db.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None:
            raise ToolError("File not found")
        app.db.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))
        app.db.execute("DELETE FROM queue WHERE file_id=?", (file_id,))
    library.remove(file_id)
    return as_text({"deleted": file_id})


@registry.tool("rename_file",
               "Rinomina un file pronto da stampare.",
               schema(file_id={"type": "integer"}, name={"type": "string", "description": "Nuovo nome senza estensione"}),
               control=True)
def tool_rename_file(app, args):
    printer_id(app.cfg["printers"], args)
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
    with app.db:
        if app.db.execute("SELECT 1 FROM uploads WHERE file_id=?", (file_id,)).fetchone() is None:
            raise ToolError("File not found")
        app.db.execute("UPDATE uploads SET name=? WHERE file_id=?", (stored, file_id))
    return as_text({"file_id": file_id, "name": stored})


# --- Print requests: a link or a model becomes a row, sliced by Orca-Cad or by the server ---

# Free model sites Orca-Cad can download from: the host decides the source.
SOURCE_URL = re.compile(r"https://(www\.)?(printables|thingiverse)\.com/[\w./?=&%#~+:-]{1,400}")
# A model sent from the phone; Orca-Cad fetches it from GET /requests/<id>/file.
MODEL_NAME = re.compile(r"[\w .()+-]{1,120}\.(stl|3mf|step|stp)", re.IGNORECASE)
# Where a request may come from for each new status. Orca-Cad sets working/ready/failed, the app sets started.
# blocked = Orca-Cad waits for the user; its note (English, shown in the app) says what to do.
REQUEST_MOVES = {"working": ("pending", "blocked"), "blocked": ("pending", "working", "blocked"),
                 "ready": ("pending", "working", "blocked"), "failed": ("pending", "working", "blocked"),
                 "done": ("pending", "working", "blocked"), "started": ("ready",), "draft": ("working", "blocked")}
# draft = model fetched, waiting for the app's slice_request; draft -> pending happens only there.
OPEN_REQUESTS = ("pending", "working", "blocked", "ready", "failed", "draft")


def wake_orca(app, request_id):
    """Tell Orca-Cad the queue changed. Best effort: Orca-Cad also reads the queue when it starts."""
    url = app.cfg.get("orca_wake_url")
    if not url:
        return None

    def send():
        req = urllib.request.Request(url, data=json.dumps({"request_id": request_id}).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "Authorization": "Bearer " + app.cfg.get("orca_wake_token", "")})
        try:
            urllib.request.urlopen(req, timeout=5).close()
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread


@registry.tool("cancel_request",
               "Annulla una richiesta di link aperta.",
               schema(request_id={"type": "integer"}),
               control=True)
def tool_cancel_request(app, args):
    printer_id(app.cfg["printers"], args)
    rid = args.get("request_id")
    if type(rid) is not int:
        raise ToolError("request_id deve essere un intero")
    marks = ",".join("?" * len(OPEN_REQUESTS))
    engine = "orca"
    with app.db:
        n = app.db.execute(f"UPDATE print_requests SET status='cancelled' WHERE id=? AND printer=? AND status IN ({marks})",
                           (rid, args["printer"], *OPEN_REQUESTS)).rowcount
        if n:
            engine = app.db.execute("SELECT COALESCE(engine, 'orca') FROM print_requests WHERE id=? AND printer=?",
                                    (rid, args["printer"])).fetchone()[0]
    if not n:
        raise ToolError("Richiesta non trovata o gia' chiusa")
    if engine == "orca":
        wake_orca(app, rid)
    else:
        app.slice_wake.set()
    return as_text({"request_id": rid, "outcome": "cancelled"})


def request_engine(args):
    """engine: "server" by default only with a slot and the slicer up, else "orca"."""
    engine = args.get("engine") or ("server" if args.get("slot") and slicer.available() else "orca")
    if engine not in ("server", "orca"):
        raise ToolError("engine deve essere server o orca")
    return engine


@registry.tool("request_print",
               "Mette in coda un link Printables o Thingiverse per Orca-Cad, che lo scarica e lo affetta. draft=true: Pygmy scarica soltanto e la richiesta si ferma in draft con facts (piatti, colori) finche' l'app non manda slice_request.",
               optional_props(("url", "copies"), url={"type": "string", "description": "https://www.printables.com/..."}, copies={"type": "integer", "minimum": 1, "maximum": 20, "description": "How many copies of the model Orca-Cad should put on the plate (default 1)"}, draft={"type": "boolean"}),
               control=True)
def tool_request_print(app, args):
    printer_id(app.cfg["printers"], args)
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
        raw = read_status(app.links, args["printer"])
        slot_filament(app, args["printer"], raw, slot)
    with app.db:
        cur = app.db.execute("INSERT INTO print_requests (printer, url, created, status, source, copies, engine, choices, "
                             "slot, stage) VALUES (?,?,?,'pending',?,?,?,?,?,?)",
                             (args["printer"], url, time.time(), match[2], copies, engine,
                          json.dumps(choices) if choices is not None else None, slot, "fetch" if draft else None))
    rid = cur.lastrowid
    if draft:
        app.slice_wake.set()
        return as_text({"request_id": rid, "printer": args["printer"], "url": url, "outcome": "fetching"})
    if engine == "orca":
        woke = wake_orca(app, rid) is not None
        return as_text({"request_id": rid, "printer": args["printer"], "url": url, "copies": copies,
                        "engine": engine, "outcome": "queued for Orca-Cad", "orca_cad_woken": woke})
    app.slice_wake.set()
    return as_text({"request_id": rid, "printer": args["printer"], "url": url, "copies": copies,
                    "engine": engine, "outcome": "queued for slicing"})


def store_model(app, rid, data):
    """Keep the model bytes of request rid (inside a DB transaction); bytes of closed requests go."""
    marks = ",".join("?" * len(OPEN_REQUESTS))
    app.db.execute("DELETE FROM models WHERE request_id=?", (rid,))
    app.db.execute("INSERT INTO models (request_id, data) VALUES (?,?)", (rid, data))
    app.db.execute(f"DELETE FROM models WHERE request_id NOT IN (SELECT id FROM print_requests WHERE status IN ({marks}))",
                   OPEN_REQUESTS)


def save_model(app, name, data):
    """Keep a Print now model in the library, once per name and bytes; nothing is deleted automatically."""
    if app.db is None:
        return
    with app.db:
        if app.db.execute("SELECT 1 FROM model_library WHERE name=? AND data=?", (name, data)).fetchone() is None:
            app.db.execute("INSERT INTO model_library (name, size, added, data) VALUES (?,?,?,?)",
                           (name, len(data), time.time(), data))


def upload_model(app, alias, name, data, engine=None, choices=None, slot=None, draft=False):
    """A model file from the phone becomes a request; sliced on the server or by Orca-Cad.
    draft: stop at status draft with the model's facts; the app slices later with slice_request."""
    printer_id(app.cfg["printers"], {"printer": alias})
    if not MODEL_NAME.fullmatch(name):
        raise ToolError("Formato non ammesso: serve un file STL, 3MF o STEP")
    if name.lower().endswith(".gcode.3mf"):  # already sliced: it belongs to Files, never to the slicer
        raise ToolError("This file is already sliced: it goes to Files, not to Print now.")
    save_model(app, name, data)
    if draft:
        facts = slicer.model_facts(name, data)  # several plates: the app asks which one
        with app.db:
            cur = app.db.execute("INSERT INTO print_requests (printer, url, created, status, source, file_name, file_size, "
                                 "engine, facts) VALUES (?,'',?,'draft','upload',?,?,'server',?)",
                                 (alias, time.time(), name, len(data), json.dumps(facts)))
            store_model(app, cur.lastrowid, data)
        return {"id": cur.lastrowid, "facts": facts}
    engine = engine or ("server" if slot and slicer.available() else "orca")
    if engine not in ("server", "orca"):
        raise ToolError("engine deve essere server o orca")
    if choices is not None and not isinstance(choices, dict):
        raise ToolError("choices deve essere un oggetto")
    if engine == "server":
        raw = read_status(app.links, alias)
        slot_filament(app, alias, raw, slot)
    marks = ",".join("?" * len(OPEN_REQUESTS))
    with app.db:
        cur = app.db.execute("INSERT INTO print_requests (printer, url, created, status, source, file_name, file_size, "
                             "engine, choices, slot) VALUES (?,'',?,'pending','upload',?,?,?,?,?)",
                             (alias, time.time(), name, len(data), engine,
                          json.dumps(choices) if choices is not None else None, slot))
        app.db.execute("INSERT INTO models (request_id, data) VALUES (?,?)", (cur.lastrowid, data))
        # Keep the bytes only while their request is open.
        app.db.execute(f"DELETE FROM models WHERE request_id NOT IN (SELECT id FROM print_requests WHERE status IN ({marks}))",
                       OPEN_REQUESTS)
    rid = cur.lastrowid
    if engine == "orca":
        woke = wake_orca(app, rid) is not None
        return {"request_id": rid, "file_name": name, "file_size": len(data), "engine": engine,
                "outcome": "queued for Orca-Cad", "orca_cad_woken": woke}
    app.slice_wake.set()
    return {"request_id": rid, "file_name": name, "file_size": len(data), "engine": engine,
            "outcome": "queued for slicing"}


# --- The model library: models uploaded in Print now, kept for every printer ---

@registry.tool("model_list", "", {"required": []}, control=True, app_only=True)
def tool_model_list(app, _args):
    rows = app.db.execute("SELECT id, name, size, added FROM model_library ORDER BY id DESC").fetchall()
    keys = ("id", "name", "size", "added")
    return as_text({"models": [dict(zip(keys, row)) for row in rows]})


@registry.tool("model_use", "", {"required": []}, control=True, app_only=True)
def tool_model_use(app, args):
    """A new draft from a stored model: the same call and result as a Print now upload."""
    printer_id(app.cfg["printers"], args)
    mid = args.get("id")
    if type(mid) is not int:
        raise ToolError("Model not found")
    row = app.db.execute("SELECT name, data FROM model_library WHERE id=?", (mid,)).fetchone()
    if row is None:
        raise ToolError("Model not found")
    return as_text(upload_model(app, args["printer"], row[0], row[1], draft=True))


@registry.tool("model_rename", "", {"required": []}, control=True, app_only=True)
def tool_model_rename(app, args):
    mid, raw = args.get("id"), args.get("name")
    if type(mid) is not int or type(raw) is not str:
        raise ToolError("id and name are required")
    name = raw.strip()
    row = app.db.execute("SELECT name FROM model_library WHERE id=?", (mid,)).fetchone()
    if row is None:
        raise ToolError("Model not found")
    if not MODEL_NAME.fullmatch(name):
        name += Path(row[0]).suffix
    if not MODEL_NAME.fullmatch(name):
        raise ToolError("Invalid model name: use letters, numbers, . _ - and end with .stl, .3mf or .step")
    with app.db:
        app.db.execute("UPDATE model_library SET name=? WHERE id=?", (name, mid))
    return as_text({"id": mid, "name": name})


@registry.tool("model_delete", "", {"required": []}, control=True, app_only=True)
def tool_model_delete(app, args):
    mid = args.get("id")
    if type(mid) is not int:
        raise ToolError("Model not found")
    with app.db:
        if not app.db.execute("DELETE FROM model_library WHERE id=?", (mid,)).rowcount:
            raise ToolError("Model not found")
    return as_text({"deleted": mid})


@registry.tool("reply_request",
               "Risposta dell'utente a una richiesta blocked (per esempio una scelta o un codice richiesti): la richiesta torna pending con il campo reply per Orca-Cad.",
               schema(request_id={"type": "integer"}, reply={"type": "string"}),
               control=True)
def tool_reply_request(app, args):
    """the user answers a blocked request (e.g. a code or a choice it needs): it goes back to pending with the reply."""
    printer_id(app.cfg["printers"], args)
    rid, text = args.get("request_id"), args.get("reply")
    if type(rid) is not int or not (isinstance(text, str) and 0 < len(text.strip()) <= 300):
        raise ToolError("Serve request_id intero e una risposta di massimo 300 caratteri")
    engine = "orca"
    with app.db:
        n = app.db.execute("UPDATE print_requests SET status='pending', reply=? WHERE id=? AND printer=? AND status='blocked'",
                           (text.strip(), rid, args["printer"])).rowcount
        if n:
            engine = app.db.execute("SELECT COALESCE(engine, 'orca') FROM print_requests WHERE id=? AND printer=?",
                                    (rid, args["printer"])).fetchone()[0]
    if not n:
        raise ToolError("Richiesta non trovata o non in attesa di risposta")
    if engine == "orca":
        wake_orca(app, rid)
    else:
        app.slice_wake.set()
    return as_text({"request_id": rid, "outcome": "reply sent to Orca-Cad"})


@registry.tool("slice_request",
               "Affetta una richiesta in draft: stampante (anche diversa), uno slot per colore del modello, impostazioni, copie. standard=true ignora choices.",
               optional_props(("id", "slots"), id={"type": "integer"}, slots={"type": "array", "items": {"type": "string"}, "description": "Uno slot per colore, nell'ordine di facts.colors"}, choices={"type": "object"}, copies={"type": "integer", "minimum": 1, "maximum": 20}, standard={"type": "boolean"}),
               control=True)
def tool_slice_request(app, args):
    """The app's step 4: a draft gets its printer, one spool per model colour and settings, then slices.
    A sliced job not started yet (ready) can be sliced again with other files, copies or settings."""
    printer_id(app.cfg["printers"], args)
    printer, rid = args["printer"], args.get("id")
    slots, choices, copies = args.get("slots"), args.get("choices") or {}, args.get("copies", 1)
    if type(rid) is not int:
        raise ToolError("This job is not waiting for slicing")
    row = app.db.execute("SELECT facts FROM print_requests WHERE id=? AND status IN ('draft', 'ready')", (rid,)).fetchone()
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
    raw = read_status(app.links, printer)
    for slot in set(slots) if not isinstance(link_of(app.links, printer), MoonrakerLink) else ():  # one spool may serve several colours
        slot_filament(app, printer, raw, slot)
    if args.get("standard") is True:  # Standard drops the custom settings, not Re-orient or "fresh"
        choices = {k: True for k in ("reorient", "fresh") if choices.get(k) is True}
    if files is None:
        choices.pop("files", None)
    else:
        choices["files"] = files
    choices.pop("plate_no", None)
    if facts.get("plates", 1) > 1:
        choices["plate_no"] = plate_no
    with app.db:
        n = app.db.execute("UPDATE print_requests SET status='pending', stage='slice', printer=?, slots=?, choices=?, "
                           "copies=?, file_id=NULL, plates=NULL WHERE id=? AND status IN ('draft', 'ready')",
                           (printer, json.dumps(slots), json.dumps(choices), copies, rid)).rowcount
    if not n:
        raise ToolError("This job is not waiting for slicing")
    app.slice_wake.set()
    return as_text({"request_id": rid, "printer": printer, "outcome": "queued for slicing"})


def update_request_status(app, rid, printer, status, note, plates):
    """Move a request to `status`; plates is the ordered file_id list (or None). Returns rowcount."""
    prev = REQUEST_MOVES[status]
    with app.db:
        return app.db.execute(f"UPDATE print_requests SET status=?, note=?, file_id=COALESCE(?, file_id), "
                              f"plates=COALESCE(?, plates), next_plate=COALESCE(?, next_plate) "
                              f"WHERE id=? AND printer=? AND status IN ({','.join('?' * len(prev))})",
                              (status, note, plates[0] if plates else None, json.dumps(plates) if plates else None,
                           0 if plates else None, rid, printer, *prev)).rowcount


# --- The slice worker ---

def _plate_stem(file_name):
    r"""Sanitized file stem for plate names: [\w.-], at most 100 chars, fallback "model"."""
    return re.sub(r"[^\w.-]", "", Path(file_name or "").stem)[:100] or "model"


def _nozzle_diameter(raw):
    return (raw.get("nozzles") or [{}])[0].get("nozzle_diameter")


def _other_machines(app, printer):
    """Machine preset -> alias for every other printer, so a too-big reply can say where it fits."""
    out = {}
    for alias in app.cfg.get("printers", {}):
        if alias == printer:
            continue
        try:
            profile = commands.load_profile(app, alias)
            try:
                nozzle = _nozzle_diameter(read_status(app.links, alias))
            except Exception:
                nozzle = None
            out[slicer.machine_preset(profile.get("model"), nozzle)] = alias
        except Exception:
            continue
    return out


def _fetch_link(app, rid, source):
    """(name, data, others) of a link request; errors bubble up (-> failed)."""
    url = app.db.execute("SELECT url FROM print_requests WHERE id=?", (rid,)).fetchone()[0]
    if source in ("printables", "thingiverse"):
        return (*fetch.fetch_model(url), None)  # (name, data, others, profile)
    raise ToolError("Links are not supported yet")


def _fetch_request(app, rid, source):
    """stage='fetch': download the model, keep it, stop at draft with its facts. Never slices."""
    name, data, others, profile = _fetch_link(app, rid, source)
    facts = slicer.model_facts(name, data)  # several plates: the app asks which one
    if name.endswith(fetch.BUNDLE_EXT):  # several meshes from one page: the app asks which files
        facts["files"] = fetch.bundle_names(data)
    if profile:
        facts["profile"] = profile  # the model's print profile, shown in step 1
    note = ("Also on this page: " + ", ".join(others))[:300] if others else None
    with app.db:
        if app.db.execute("UPDATE print_requests SET status='draft', facts=?, file_name=?, file_size=?, note=? "
                          "WHERE id=? AND status='working'",
                          (json.dumps(facts), name, len(data), note, rid)).rowcount:
            store_model(app, rid, data)


def klipper_filaments(app, alias, raw, slots):
    """Klipper has no filament ids: the ACE slot picked (A1..A4), else the spool set in the app, else PLA."""
    trays = {t["slot"]: t for t in onboard.ams_trays(raw.get("ams"))}
    stored = stored_spool(app, alias)
    filaments = []
    for slot in slots:
        ace = (trays.get(slot) or {}).get("material")
        filaments.append({"filament_id": None if ace else stored.get("profile_id"),
                          "filament_type": ace or stored.get("material") or "PLA",
                          "filament_name": None if ace else catalog_name(app, stored.get("profile_id"))})
    return filaments


def _slice_request(app, rid, printer, source, file_name, choices_json, slots, copies, stage=None):
    raw = read_status(app.links, printer)
    klipper = isinstance(link_of(app.links, printer), MoonrakerLink)
    # No AMS (same test as printer_info's ams_present): every colour prints on the one loaded spool.
    if klipper:
        filaments = klipper_filaments(app, printer, raw, slots)
        feed = [254] * len(slots)
    else:
        if raw.get("ams"):
            spools = [slot_filament(app, printer, raw, slot) for slot in slots]
        else:
            spools = [slot_filament(app, printer, raw, slots[0])] * len(slots)
        filaments = [{"filament_id": s.get("profile_id"), "filament_type": s.get("material"),
                      "filament_name": catalog_name(app, s.get("profile_id"))} for s in spools]
        feed = [slot_index(s) for s in slots] if raw.get("ams") else [254] * len(slots)
    if source == "upload" or stage == "slice":  # a draft already holds its model
        m = app.db.execute("SELECT data FROM models WHERE request_id=?", (rid,)).fetchone()
        if m is None:
            raise ToolError("Could not slice this model")
        name, data, others = file_name, m[0], ()
    else:
        name, data, others, _ = _fetch_link(app, rid, source)
    profile = commands.load_profile(app, printer)
    machine = slicer.machine_preset(profile.get("model"), cfg_nozzle(printer) or _nozzle_diameter(raw))
    user = user_presets_for(printer, filaments)  # every printer: filaments and processes, machine stays the printer's
    if user and user.get("parent"):  # a bundle uploaded for this printer brings its own machine preset
        machine = user.pop("parent")
    choices = json.loads(choices_json) if choices_json else {}
    apply_default_process(app, printer, user, choices)
    process = choices.get("process")
    if process is not None and (not isinstance(process, str) or not user or process not in user["processes"]):
        choices.pop("process")  # a process profile that is not the user's is not a user choice
    if user and not (user.get("machine") or choices.get("process")
                     or any((f.get("filament_id") or "").startswith(USER_SPOOL) for f in filaments)):
        user = None  # none of the user's presets is in play: slice with the built-in ones
    if name.endswith(fetch.BUNDLE_EXT) and choices.get("files") is not None:
        name, data = fetch.bundle_pick(data, choices["files"])  # the meshes picked in step 1
    if "plate" not in choices and (mounted := plate_type(app, printer)):  # Klipper too (E3K, 2026-11-17)
        choices["plate"] = mounted  # Orca falls back to Cool Plate, which refuses PLA
    machines = _other_machines(app, printer)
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
        file_ids.append(upload_file(app, plate_name, preview.with_previews(plate["gcode_3mf"], colors))["file_id"])
        # The spools picked in step 2, one per model colour: the start sends exactly these.
        app.db.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps(feed), file_ids[-1]))
    note = ("Also on this page: " + ", ".join(others))[:300] if others else None
    if not update_request_status(app, rid, printer, "ready", note, file_ids):
        # Cancelled while slicing: drop the files nobody will print.
        if file_ids:
            marks = ",".join("?" * len(file_ids))
            with app.db:
                app.db.execute(f"DELETE FROM uploads WHERE file_id IN ({marks})", file_ids)
            for fid in file_ids:
                library.remove(fid)
        raise ToolError("Could not slice this model")


def slice_once(app):
    """Slice the oldest pending server-engine request: pending -> working -> ready/failed. True if one ran."""
    row = app.db.execute("SELECT id, printer, source, file_name, choices, slot, copies, stage, slots FROM print_requests "
                         "WHERE status='pending' AND engine='server' ORDER BY id LIMIT 1").fetchone()
    if row is None:
        return False
    rid, printer, source, file_name, choices_json, slot, copies, stage, slots = row
    if not app.db.execute("UPDATE print_requests SET status='working' WHERE id=? AND status='pending'", (rid,)).rowcount:
        return True
    try:
        if stage == "fetch":
            _fetch_request(app, rid, source)
            return True
        if slots:
            slots = json.loads(slots)
        else:
            slots = [slot]
        _slice_request(app, rid, printer, source, file_name, choices_json, slots, copies, stage)
    except Exception as err:  # never the secret: note and log carry no URL or token
        note = "Could not slice this model"
        if isinstance(err, (ToolError, slicer.SliceError, fetch.FetchError)):
            note = str(err) or note
        if isinstance(err, slicer.SliceError) and err.fits_on:
            try:
                names, _ = app_names_models(app)
            except Exception:
                names = {}
            machines = getattr(err, "other_machines", {})
            note = (note + ". Fits on: " + ", ".join(
                names.get(machines.get(m, m), machines.get(m, m)) for m in err.fits_on))[:300]
        traceback.print_exc()
        print(f"slice {rid}: {note}", file=sys.stderr, flush=True)
        with app.db:
            app.db.execute("UPDATE print_requests SET status='failed', note=? WHERE id=? AND status='working'", (note, rid))
    return True


def reset_stuck_slices(app):
    """Requests left 'working' by a restart go back to pending, or nothing slices them again."""
    with app.db:
        app.db.execute("UPDATE print_requests SET status='pending' WHERE status='working' AND engine='server'")


def slice_worker(app):
    reset_stuck_slices(app)
    while True:
        try:
            while slice_once(app):
                pass
        except Exception as err:
            print(f"slice worker: {err}", file=sys.stderr, flush=True)
        app.slice_wake.wait(10)
        app.slice_wake.clear()


# --- What Orca-Cad and the app read and move forward ---

@registry.tool("print_requests",
               "Richieste di link aperte (pending, working, ready, failed). Con id e status la richiesta avanza: working quando Orca-Cad la prende, ready con file_id quando il file e' su Pygmy, failed con note se non riesce. Una richiesta annullata dall'utente da' errore: fermati.",
               {"type": "object", "properties": {"printer": {"type": "string", "description": "Alias della stampante, per esempio a1"}, "id": {"type": "integer"}, "status": {"type": "string", "enum": list(REQUEST_MOVES)}, "file_id": {"type": "integer"}, "file_ids": {"type": "array", "items": {"type": "integer"}, "description": "Un file per piatto, in ordine di stampa"}, "note": {"type": "string"}, "done": {"type": "integer", "description": "Vecchia forma di status=done"}}, "required": ["printer"], "additionalProperties": False})
def tool_print_requests(app, args):
    printer_id(app.cfg["printers"], args)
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
                    and all(app.db.execute("SELECT 1 FROM uploads WHERE file_id=?", (f,)).fetchone() for f in plates)):
                raise ToolError("ready richiede file_id o file_ids: da 1 a 20 file caricati su Pygmy, in ordine di piatto")
        if status == "started":  # Multi-plate request: the next plate becomes the one on offer.
            row = app.db.execute("SELECT plates, next_plate FROM print_requests WHERE id=? AND printer=? AND status='ready'",
                                 (rid, printer)).fetchone()
            order = json.loads(row[0]) if row and row[0] else []
            if row and row[1] + 1 < len(order):
                with app.db:
                    app.db.execute("UPDATE print_requests SET next_plate=?, file_id=? WHERE id=?", (row[1] + 1, order[row[1] + 1], rid))
                status = None
    if status is not None:
        n = update_request_status(app, rid, printer, status, note, plates)
        if not n:
            row = app.db.execute("SELECT status FROM print_requests WHERE id=? AND printer=?", (rid, printer)).fetchone()
            if row is None:
                raise ToolError("Richiesta non trovata")
            if row[0] == "cancelled":
                raise ToolError("Richiesta annullata dall'utente: fermati e non caricare nulla")
            raise ToolError(f"Richiesta in stato {row[0]}, non puo' passare a {status}")
    marks = ",".join("?" * len(OPEN_REQUESTS))
    keys = ("id", "printer", "url", "created", "status", "file_id", "note", "plates", "plate_index",
            "source", "file_name", "file_size", "reply", "copies", "facts")
    rows = app.db.execute("SELECT id, printer, url, created, status, file_id, note, plates, COALESCE(next_plate, 0), "
                          "COALESCE(source, 'link'), file_name, file_size, reply, COALESCE(copies, 1), facts "
                          f"FROM print_requests WHERE printer=? AND status IN ({marks}) ORDER BY id", (printer, *OPEN_REQUESTS)).fetchall()
    out = [dict(zip(keys, row)) for row in rows]
    for r in out:
        r["plates"] = json.loads(r["plates"]) if r["plates"] else ([r["file_id"]] if r["file_id"] is not None else [])
        facts = r.pop("facts")
        if r["status"] == "draft":
            r["facts"] = json.loads(facts) if facts else {"plates": 1, "colors": []}
    return as_text({"requests": out})


# --- Raw G-code, and the way out of an unknown outcome ---

@registry.tool("prepare_gcode",
               "Prepara l'invio di G-code grezzo. Pygmy non controlla i limiti del G-code grezzo." + CONFIRM_RULE,
               schema(gcode={"type": "string", "description": "G-code da inviare, max 2000 caratteri"}),
               control=True)
def tool_prepare_gcode(app, args):
    pid = printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    gcode = args.get("gcode")
    if not isinstance(gcode, str) or not gcode.strip():
        raise ToolError("gcode deve essere una stringa non vuota")
    if len(gcode) > 2000:
        raise ToolError("gcode troppo lungo: massimo 2000 caratteri")
    with app.command_lock:
        commands.direct_ready(app, "prepare_gcode", alias, parked)
        summary = f"Invio del G-code grezzo a {alias}: '{gcode}'. Pygmy non controlla i limiti del G-code grezzo."
        jpeg, photo = plate_shot(app, pid)
        return [image_content(jpeg)] + commands.issue_token(app, alias, "gcode", {"gcode": gcode}, summary, **photo)


@registry.tool("confirm_gcode",
               "Invia il G-code preparato, dopo il si' dell'utente." + CONFIRM_RULE,
               schema(**TOKEN, **KEY),
               control=True)
def tool_confirm_gcode(app, args):
    def send(params):
        text = params["gcode"]
        return link_of(app.links, args["printer"]).gcode(text), text
    return commands.run_direct(app, "confirm_gcode", args, "gcode", None, parked, send,
                                 after_sent=lambda alias: app.axes.pop(alias, None))


@registry.tool("recheck",
               "Rilegge lo stato dopo un esito sconosciuto e sblocca la stampante. Non reinvia nulla; un avvio rimasto in coda viene annullato.",
               schema(),
               control=True)
def tool_recheck(app, args):
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    with app.command_lock:
        result = commands.settle_lock(app, alias)
        if result is None:
            return as_text({"printer": alias, "locked": False})
        return as_text({**result, "locked": False})
