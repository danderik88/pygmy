"""The user's own OrcaSlicer presets: a bundle uploaded for one printer, and the Orca Cloud account shared by all.

Both are files in the `orca` folder of the state directory. Sign-in passwords only pass through to the slicer.
"""
import base64
import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import onboard
import slicer
from core.registry import Registry
from core.schema import as_text
from errors import ToolError
from tools.printers import app_added, model_from_cfg, store_path

registry = Registry()

USER_SPOOL = "user:"  # a spool id that names one of the user's own filament presets: "user:My PLA"


# --- Presets: a bundle uploaded for one printer, plus the Orca Cloud account's ---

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


def apply_default_process(app, printer, user, choices):
    """No process picked in Print now: the printer's default print profile, if it is still one of the user's."""
    if choices.get("process") is None and user:
        name = default_process_of(app, printer)
        if name in user["processes"]:
            choices["process"] = name


def default_process_of(app, alias):
    """The print profile Standard uses on this printer, or None (also without a database, as in status tests)."""
    try:
        row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='pygmy_default_process'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):
        return None
    return row[0] if row else None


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


@registry.tool("orca_profiles", "", control=True, app_only=True)
def tool_orca_profiles(app, args):
    """Upload (bundle_b64), pick the loaded filament (loaded), or just read the state. Klipper printers only."""
    alias = args["printer"]
    store = app_added(alias)
    if not onboard.is_klipper(store[alias].get("model")):
        raise ToolError("Your own Orca profiles are for Klipper printers")
    path = orca_file(alias)
    with app.add_lock:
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


# --- The Orca Cloud account ---

ORCA_CLOUD_EVERY_S = 600


def orca_cloud_sync(app):
    """Keep the account's filaments and processes in _cloud.json; the account is global, machines never come from it."""
    data = slicer.orca_user()
    if not data:
        return
    digest = hashlib.sha256(data).hexdigest()
    if app.orca_cloud_digest.get("bundle") == digest:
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
    app.orca_cloud_digest["bundle"] = digest
    print(f"orca cloud: {len(bundle['filaments'])} filaments, {len(bundle['processes'])} processes", flush=True)


def watch_orca_cloud(app):
    while True:
        time.sleep(ORCA_CLOUD_EVERY_S)
        if not slicer.configured():  # no slicer on this install: nothing to sync, nothing to log
            continue
        try:
            orca_cloud_sync(app)
        except Exception as err:  # the slicer may be down: try again next round
            print(f"orca cloud: {type(err).__name__}", flush=True)


@registry.tool("orca_cloud",
               "Account Orca Cloud, uno solo per tutte le stampanti: stato e accesso con Google, Apple, GitHub o email. Fornisce filamenti e processi; la macchina resta quella della stampante. Azioni: status, login, login_paste, login_done, logout.",
               {"type": "object", "properties": {"printer": {"type": "string", "description": "Ignorato: l'account e' globale"}, "action": {"type": "string", "enum": ["status", "login", "login_paste", "login_done", "logout"]}, "provider": {"type": "string", "enum": ["google", "apple", "github", "email"]}, "email": {"type": "string"}, "password": {"type": "string"}, "url": {"type": "string", "description": "Indirizzo incollato dall'utente dopo l'accesso nel browser"}}, "required": [], "additionalProperties": False},
               control=True)
@registry.tool("orca_cloud", "", control=True, app_only=True)
def tool_orca_cloud(app, args):
    """Orca Cloud through the slicer: status and the sign-in window. Global, no printer argument."""
    action = args.get("action") or "status"
    try:
        if action == "login":
            slicer.orca_login("start", provider=args.get("provider") or "google",
                              email=args.get("email") or "", password=args.get("password") or "")
        if action == "logout":
            slicer.orca_login("logout")
            app.orca_cloud_digest.clear()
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
            orca_cloud_sync(app)  # cheap when nothing changed: the digest skips it
    except slicer.SliceError as err:
        raise ToolError(str(err)) from None
    bundle = load_cloud_bundle()
    return as_text({"logged_in": bool(status.get("logged_in")), "login_open": bool(status.get("login_open")),
                    "login_state": status.get("state"), "login_link": status.get("url"),
                    "login_error": status.get("error"),
                    "filaments": len(bundle["filaments"]), "processes": len(bundle["processes"])})
