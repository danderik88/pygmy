"""What a tool declares and returns: the input schema helpers, the shared arguments and the text reply."""
import base64
import json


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


def image_content(jpeg):
    return {"type": "image", "data": base64.b64encode(jpeg).decode(), "mimeType": "image/jpeg"}


def as_text(data):
    return [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]
