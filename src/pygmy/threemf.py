"""Reading 3MF files: metadata, filament weight, the sliced plate and its picture, the objects on a plate. Pure: no server state."""
import base64
import io
import json
import math
import re
import zipfile
import zlib

import preview
from errors import ToolError


MAX_METADATA = 8 << 20


# Typical g/cm3, used only when the slicer profile says 0 (OrcaSlicer 2.4.2 CLI). The result is an estimate.
TYPICAL_DENSITY = {"PLA": 1.24, "PETG": 1.27, "ABS": 1.04, "ASA": 1.07, "TPU": 1.21}


def _thumb_of_3mf(data):
    return plate_png(data, f"Metadata/plate_{sliced_plate(data)}.png", True)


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


def _objects_note(objects):
    if not objects:
        return "This file has no object list: turn on Label objects in the slicer, slice again and print that file"
    if len(objects) == 1:
        return "This plate has a single object: nothing to skip, use Stop to end the print"
    return None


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
