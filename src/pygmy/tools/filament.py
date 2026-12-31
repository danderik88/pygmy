"""Filament: which spool feeds each colour of a file, whether a file fits a printer, the spool catalog, and what the user declares (nozzle, spool, plate, drying).

The start checks (`check_compatible`, `slots_feed`, `spool_sheet`) run while `execute` or a prepare holds `app.command_lock`,
which is not reentrant: nothing they call may take it.
"""
import json
import os
import re
import sys
from pathlib import Path

import ftps
import library
import onboard
from core import commands
from core.lookup import link_of, printer_id, read_status
from core.registry import Registry
from core.schema import KEY, as_text, optional_props, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from motion import parked
from printer_link import PUSHALL, with_sequence
from threemf import filaments_of
from tools.accessories import accessories_load
from tools.orca import USER_SPOOL, filament_type_of, load_cloud_bundle, orca_file, user_chain
from tools.printers import model_code

registry = Registry()


# --- A file and the plate, nozzle and filaments it needs ---

def load_upload(app, file_id):
    row = None
    if type(file_id) is int:
        row = app.db.execute("SELECT name, model, nozzle, filament, time_s, weight_g, plate FROM uploads WHERE file_id=?", (file_id,)).fetchone()
    if row is None:
        raise ToolError("This file is not on Pygmy: upload or slice it first")
    return dict(zip(("name", "model", "nozzle", "filament", "time_s", "weight_g", "plate"), row))


def upload_filaments(app, file_id):
    """Every filament in the stored 3mf: [{"id", "type", "color"}], id 1-based. Empty when unreadable."""
    if app.db is None:
        return []
    try:
        data = library.read(file_id)
    except FileNotFoundError:
        return []
    return filaments_of(data)


def upload_color(app, file_id):
    """The plate's filament colour from the stored 3mf, or None."""
    for filament in upload_filaments(app, file_id):
        match = re.match(r"#[0-9A-Fa-f]{6}", filament["color"])
        if match:
            return match[0]
    return None


def plate_type(app, alias):
    row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='plate_type'", (alias,)).fetchone()
    return row[0] if row else None


def plate_mismatch(app, alias, upload):
    """The file's plate against the one declared in the app. Files sliced before the check carry no plate."""
    wanted = upload.get("plate")
    if wanted is None or isinstance(link_of(app.links, alias), MoonrakerLink):  # Klipper beds are not Bambu plates
        return None
    mounted = plate_type(app, alias)
    if mounted is None:
        return f"This file needs the {wanted} plate: say which plate is on the printer"
    if mounted != wanted:
        return f"The {mounted} plate is set, this file needs the {wanted} plate"
    return None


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


NO_FILAMENT_TRAY = 255


def check_compatible(app, profile, upload, raw, color=None, file_id=None, filaments=None, alias=None):
    reason = file_fits(profile, upload, raw, alias)
    if reason:
        return reason
    if profile.get("kind") == "moonraker":
        return None  # Klipper: no AMS feed to compare; the ACE tool mapping is the user's macro
    ams = onboard.ams_trays(raw.get("ams"))
    if not ams and raw.get("tray_now") == NO_FILAMENT_TRAY:
        return "nessun filamento caricato"
    if not filaments:
        filaments = upload_filaments(app, file_id) if file_id is not None else []
    if ams and len(filaments) >= 2:
        return None  # like Bambu: the sheet opens, an unmatched colour shows there and blocks the start
    if file_id is not None:
        try:
            picked = chosen_feed(app, file_id, raw)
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


# --- Slots: the ids the app draws, the index the printer takes ---

def slot_index(slot):
    """'A1'..'D4' or 'HT1'..'HT9' -> AMS tray index, anything else (the external spool) -> 254."""
    if isinstance(slot, str) and re.fullmatch(r"[A-D][1-4]", slot):
        return (ord(slot[0]) - 65) * 4 + int(slot[1]) - 1
    ht = re.fullmatch(r"HT([1-9])", slot) if isinstance(slot, str) else None
    if ht:
        return (127 + int(ht.group(1))) * 4
    return 254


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


def hex_color(color):
    """'#RRGGBB' from a file colour (#RRGGBB) or a tray colour (RRGGBBAA); None when unknown."""
    match = re.match(r"#?([0-9A-Fa-f]{6})", color or "")
    return "#" + match[1].upper() if match else None


# --- Which spool feeds which colour ---

def feed_for(upload, raw, color):
    """(feed, note): AMS tray index or 254 (external), for whatever is attached now. ValueError if nothing fits."""
    tray = (raw.get("vt_tray") or [{}])[0] or {}
    return onboard.pick_feed(upload["filament"], color, onboard.ams_trays(raw.get("ams")),
                             {"material": tray.get("tray_type"), "color": tray.get("tray_color")})


def pick_slot(app, slot, file_id, raw):
    """Store the AMS tray the agent chose for this one-filament file, like Print now; ToolError naming what is loaded."""
    slot = str(slot).strip().upper()
    slot = "HT1" if slot == "HT" else slot
    if slot != "EXTERNAL" and not re.fullmatch(r"[A-D][1-4]|HT[1-9]", slot):
        raise ToolError(f"Unknown slot {slot}: use A1..D4, HT, HT1..HT9 or external")
    index = slot_index(slot)
    filaments = upload_filaments(app, file_id)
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
    if app.db is not None:
        app.db.execute("UPDATE uploads SET feed=? WHERE file_id=?", (json.dumps([index]), file_id))
        app.db.commit()
    return index


def chosen_feed(app, file_id, raw):
    """The trays picked in Print now for this file, checked against what is loaded now; None when nothing was picked.

    ValueError (English, for the app) when a picked slot is now empty or holds another material.
    """
    row = app.db.execute("SELECT feed FROM uploads WHERE file_id=?", (file_id,)).fetchone() if app.db is not None else None
    if not row or not row[0]:
        return None
    feed = tuple(json.loads(row[0]))
    trays = {t["index"]: t for t in onboard.ams_trays(raw.get("ams"))}
    for f in upload_filaments(app, file_id):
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


def plate_filaments(filaments, upload, color):
    """The plate's filaments; one from the file's summary when the 3mf lists none."""
    return filaments or [{"id": 1, "type": upload.get("filament") or "", "color": color or ""}]


def spool_sheet(app, alias, raw, upload, color, filaments, stored=None):
    """{"feed", "trays", "fixed"} for the start sheet: the spool per colour, preset to `stored` (Print now) else automatic."""
    filaments = plate_filaments(filaments, upload, color)
    vt = (raw.get("vt_tray") or [{}])[0] or {}
    ams = onboard.ams_trays(raw.get("ams"))
    one = lambda: [{"index": 0, "type": upload.get("filament") or filaments[0]["type"],  # noqa: E731
                    "color": hex_color(color or filaments[0]["color"]), "slot": "external", "auto": "external"}]
    if isinstance(link_of(app.links, alias), MoonrakerLink):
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


def token_filaments(app, params):
    """The plate's filaments for the params a start token carries."""
    job = params.get("reprint")
    if job:
        return plate_filaments(job.get("filaments"), {"filament": job.get("filament")}, None)
    return plate_filaments(upload_filaments(app, params["file_id"]), load_upload(app, params["file_id"]), None)


# --- What is loaded ---

def stored_spool(app, alias):
    """The external spool set in the app for a printer that cannot store it (Klipper)."""
    if app.db is None:
        return {}
    row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='spool'", (alias,)).fetchone()
    try:
        stored = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        return {}
    return stored if isinstance(stored, dict) else {}


def external_filament(app, alias, raw):
    tray = (raw.get("vt_tray") or [{}])[0]
    if not tray.get("tray_type") and isinstance(app.links.get(alias), MoonrakerLink):
        # Klipper has no tray: the spool is the one set in the app.
        stored = stored_spool(app, alias)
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


def printer_filaments(app, alias, raw):
    """The spools this printer can run, as exposed by tool_printer_info."""
    trays = onboard.ams_trays(raw.get("ams"))
    if trays:
        ext = external_filament(app, alias, raw)
        return [{**{k: t[k] for k in ("slot", "material", "color", "profile_id")}, "brand": None, "subtype": t["name"],
                 "color_name": None, "remain_pct": t["remain"], "grams_remaining": None, "grams_source": "unknown"}
                for t in trays] + ([ext] if ext["material"] else [])
    return [] if raw.get("tray_now") == NO_FILAMENT_TRAY else [external_filament(app, alias, raw)]


def slot_filament(app, alias, raw, slot):
    """The printer filament whose slot is `slot`, or ToolError. A slot without a filament id cannot be picked."""
    if not isinstance(slot, str) or not slot:
        raise ToolError("Set this spool in Filament first")
    for filament in printer_filaments(app, alias, raw):
        if filament["slot"] == slot:
            if not filament.get("profile_id"):
                raise ToolError("Set this spool in Filament first")
            return filament
    raise ToolError("Set this spool in Filament first")


# --- The catalog a spool is picked from ---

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
def spool_catalog(app):
    path = app.cfg.get("profiles") or ""
    if path not in app.spool_catalogs:
        entries = None
        if path:
            try:
                entries = json.loads((Path(path) / "filaments.json").read_text())["filaments"]
            except (OSError, ValueError, KeyError, TypeError):
                entries = None
        app.spool_catalogs[path] = entries if isinstance(entries, list) and entries else [
            {"id": k, "name": v[0], "vendor": VENDORS.get(v[0].split()[0], v[0].split()[0]),
             "type": v[1], "min": v[2], "max": v[3], "models": "all"} for k, v in SPOOL_PROFILES.items()]
    return app.spool_catalogs[path]


USER_VENDOR = "My Orca profiles"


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


@registry.tool("studio_presets", "", control=True, app_only=True)
def tool_studio_presets(app, args):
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


def spool_entries(app, alias):
    """Catalog entries a spool of this printer can be set to: the user's Orca filaments come first, on any printer,
    then the Bambu Studio presets the user added."""
    return user_spool_entries(alias) + studio_entries() + spool_catalog(app)


def name_slots(app, alias, slots):
    """Slots set by hand carry only a profile id: give them the name of that profile, if Pygmy knows it."""
    missing = [sl for sl in slots if isinstance(sl, dict) and not sl.get("name") and sl.get("profile_id")]
    if missing:
        names = {e["id"]: e["name"] for e in spool_entries(app, alias)}
        for sl in missing:
            sl["name"] = names.get(sl["profile_id"])


def catalog_name(app, profile_id):
    """The catalog name of a spool id (GFL04 -> Overture PLA): the slicer matches by name when its ids differ."""
    return next((e["name"] for e in spool_catalog(app) if e["id"] == profile_id), None) if profile_id else None


def spool_profiles(app, alias):
    """The filaments this printer can run: the ones for its slicer model plus the universal ("all") ones."""
    try:
        model = commands.load_profile(app, alias).get("slicer_model")
    except ToolError:
        model = None
    return [{"id": e["id"], "name": e["name"], "material": e["type"], "vendor": e["vendor"], "min": e["min"], "max": e["max"]}
            for e in spool_entries(app, alias) if e.get("models") == "all" or model in (e.get("models") or [])]


# --- What the user declares: nozzle, spool, plate; AMS tag reading and drying ---

NOZZLE_DIAMETERS = (0.2, 0.4, 0.6, 0.8)
NOZZLE_TYPES = ("stainless_steel", "hardened_steel")
# Orca's curr_bed_type names, so Orca-Cad slices for the plate on the bed. The A1 does not store it: Pygmy does.
PLATE_TYPES = ("Textured PEI Plate", "High Temp Plate", "Cool Plate", "Supertack Plate", "Engineering Plate", "Textured Cool Plate")


def publish_send(app, alias, payload):
    def send(_):
        return link_of(app.links, alias).publish(with_sequence(payload)), json.dumps(payload, ensure_ascii=False)
    return send


def pushall(app, alias):
    link_of(app.links, alias).publish(PUSHALL)


@registry.tool("set_nozzle",
               "Dichiara l'ugello montato (diametro e tipo), scritto nella stampante. Solo a stampante ferma.",
               schema(diameter={"type": "number", "enum": list(NOZZLE_DIAMETERS)}, type={"type": "string", "enum": list(NOZZLE_TYPES)}, **KEY),
               control=True)
def tool_set_nozzle(app, args):
    diameter, kind = args.get("diameter"), args.get("type")
    if type(diameter) not in (int, float) or diameter not in NOZZLE_DIAMETERS:
        raise ToolError("diameter deve essere 0.2, 0.4, 0.6 o 0.8")
    if kind not in NOZZLE_TYPES:
        raise ToolError("type deve essere stainless_steel o hardened_steel")
    payload = {"system": {"command": "set_accessories", "accessory_type": "nozzle", "nozzle_diameter": diameter, "nozzle_type": kind}}
    return commands.run_direct(app, "set_nozzle", args, "set_nozzle", {"diameter": diameter, "type": kind}, parked,
                                 publish_send(app, args.get("printer"), payload), after_sent=lambda alias: pushall(app, alias))


@registry.tool("set_spool",
               "Dichiara un filamento (profilo filamento e colore RRGGBBAA), scritto nella stampante: la bobina esterna (solo a stampante ferma) o lo slot AMS indicato (anche durante la stampa).",
               optional_props(("profile_id", "color"), profile_id={"type": "string", "description": "Id da printer_info, choices.spool_profiles"}, color={"type": "string", "description": "RRGGBBAA esadecimale maiuscolo"}, slot={"type": "string", "pattern": "^(?:[A-D][1-4]|HT[1-9])$", "description": "Slot AMS da modificare, per esempio A2 o HT1. Senza: la bobina esterna."}, **KEY),
               control=True)
def tool_set_spool(app, args):
    profile, color, slot = args.get("profile_id"), args.get("color"), args.get("slot")
    entry = next((e for e in spool_entries(app, args.get("printer")) if e["id"] == profile), None) if isinstance(profile, str) else None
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
    if slot is None and isinstance(app.links.get(args.get("printer")), MoonrakerLink):
        # Klipper has no tray to write: Pygmy keeps the external spool for status, slicing and the app.
        with app.db:
            app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'spool', ?)",
                           (args["printer"], json.dumps({"profile_id": profile, "color": color,
                                                     "material": material, "name": entry["name"]})))
        return as_text({"printer": args["printer"], "action": "set_spool", "outcome": "sent",
                        "detail": f"bobina esterna: {material} {color}"})
    # An AMS slot only stores what is in it, like Bambu Studio does mid-print; the external spool keeps the parked rule.
    return commands.run_direct(app, "set_spool", args, "set_spool", direct, None if slot else parked,
                                 publish_send(app, args.get("printer"), payload), after_sent=lambda alias: pushall(app, alias))


PRINTING = ("RUNNING", "PREPARE", "PAUSE")


@registry.tool("read_filament",
               "Rilegge il tag RFID di uno slot AMS (la bobina gira). Mai mentre quell'AMS alimenta la stampa.",
               schema(slot={"type": "string", "pattern": "^(?:[A-D][1-4]|HT[1-9])$", "description": "Slot AMS, per esempio A1 o HT1"}, **KEY),
               control=True)
def tool_read_filament(app, args):
    """Ask the AMS to read a slot's RFID tag again (it turns the spool), as Bambu Studio's refresh does."""
    printer_id(app.cfg["printers"], args)
    slot = args.get("slot")
    index = slot_index(slot) if isinstance(slot, str) else 254
    if index == 254:
        raise ToolError("slot deve essere da A1 a D4 o da HT1 a HT9")
    unit, tray = index // 4, index % 4
    raw = read_status(app.links, args["printer"])
    now = raw.get("tray_now")
    try:
        now = int(now)
    except (TypeError, ValueError):
        now = 255
    # the user: never while this AMS feeds the print (254/255 = external spool / none).
    if raw.get("state") in PRINTING and now < 254 and (now // 4 == unit or (unit >= 128 and now == unit)):
        raise ToolError(f"AMS {onboard.unit_letter(unit)} sta alimentando la stampa: rileggi a stampa finita")
    payload = {"print": {"command": "ams_get_rfid", "ams_id": unit, "slot_id": tray}}
    return commands.run_direct(app, "read_filament", args, "read_filament", {"slot": slot}, None,
                                 publish_send(app, args.get("printer"), payload), after_sent=lambda alias: pushall(app, alias))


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


@registry.tool("ams_dry",
               "Asciuga un AMS 2 Pro o AMS HT (asciugatura con riscaldatore). Mai durante una stampa; l'AMS HT arriva a 85 °C, gli altri a 65 °C.",
               optional_props(("unit", "action"), unit={"type": "string", "description": "Lettera AMS A-D oppure l'id riportato dalla stampante"}, action={"type": "string", "enum": ["start", "stop"]}, temp={"type": "integer", "description": "Gradi Celsius, 45-65 oppure 45-85 per AMS HT"}, hours={"type": "integer", "description": "Ore di asciugatura, 1-24"}, **KEY),
               control=True)
@registry.tool("ams_dry", "", control=True, app_only=True)
def tool_ams_dry(app, args):
    """Start or stop drying on an AMS 2 Pro / AMS HT unit, as Bambu Studio sends it."""
    printer_id(app.cfg["printers"], args)
    printer, action = args["printer"], args.get("action")
    if action not in ("start", "stop"):
        raise ToolError("action must be start or stop")
    raw = read_status(app.links, printer)
    found = ams_unit_of(raw, args.get("unit"))
    if found is None:
        raise ToolError("No such AMS on this printer")
    uid, unit = found
    model = unit.get("model")
    if model not in DRY_MODELS:
        feeder = next((a for a in accessories_load(app) if a["kind"] == "dryer" and a["printer"] == printer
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
    commands.run_direct(app, "ams_dry", args, "ams_dry", {"unit": args.get("unit"), "action": action, "temp": temp, "hours": hours},
                          None, publish_send(app, printer, payload), after_sent=lambda alias: pushall(app, alias))
    return as_text({"sent": True})


@registry.tool("set_plate",
               "Dichiara il piatto montato (nomi OrcaSlicer). La A1 non lo memorizza: lo tiene Pygmy e lo riporta in printer_info.",
               schema(plate={"type": "string", "enum": list(PLATE_TYPES)}),
               control=True)
def tool_set_plate(app, args):
    printer_id(app.cfg["printers"], args)
    plate = args.get("plate")
    if plate not in PLATE_TYPES:
        raise ToolError("plate deve essere uno di " + ", ".join(PLATE_TYPES))
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'plate_type', ?)", (args["printer"], plate))
    return as_text({"printer": args["printer"], "plate_type": plate, "outcome": "saved"})
