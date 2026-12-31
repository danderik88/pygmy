"""The routes a new device uses before it has a key: a code typed in, or a request the app allows."""
import json
import threading

import devices
import notify
from ha import bridge as ha_bridge


def pair(h):
    """No bearer: a new device trades the 6-digit code from Add a device for its key."""
    h.close_connection = True
    try:
        length = int(h.headers.get("Content-Length", ""))
        body = json.loads(h.rfile.read(length)) if 0 <= length <= 1024 else {}
    except (ValueError, RecursionError):
        body = {}
    key = devices.redeem(body.get("code") if isinstance(body, dict) else None)
    return h.reply(200, {"key": key}) if key else h.reply(400, {"errore": "code not valid"})


def pair_request(h):
    """No bearer: Home Assistant asks to connect; the app allows or denies it."""
    app = h.app
    h.close_connection = True
    try:
        length = int(h.headers.get("Content-Length", ""))
        body = json.loads(h.rfile.read(length)) if 0 <= length <= 1024 else None
    except (ValueError, RecursionError):
        body = None
    if not isinstance(body, dict):
        return h.reply(400, {"error": 'body must be {"name": str}'})
    name = body.get("name", "Home Assistant")
    if not app.db_path:
        return h.reply(503, {"error": "Pygmy has no database: pairing needs control mode"})
    mode = ha_bridge.ha_mode(app)
    if mode != "integration":
        return h.reply(503, {"error": ha_bridge.ha_refusal(app)})
    ip = h.client_address[0]
    try:
        rid = devices.request(name, ip)
    except ValueError as err:
        return h.reply(429 if str(err).startswith("too many") else 400, {"error": str(err)})
    if app.db is not None:
        name = name.strip()
        text = f"{name} ({ip}) wants to connect to Pygmy. Open the app to allow it."
        threading.Thread(target=notify.dispatch, args=(app.db, f"{name} wants to connect", text, "/app"),
                         daemon=True).start()
    h.reply(200, {"request": rid})


def pair_poll(h, rid):
    h.close_connection = True
    state = devices.poll(rid)
    if state is None:
        return h.reply(404, {"error": "unknown request"})
    h.reply(200, state)
