"""What each path answers. The tables are at the end of the file; `h` is the Handler of the request, `h.app` the App.

A path, a status code or a header here is a contract with the installed apps, Home Assistant, go2rtc and Obico:
tests/test_http_golden.py compares them all.
"""
import hmac
import json
import sys
import time
import urllib.parse
from pathlib import Path

import camera
from errors import ToolError
from ha import bridge as ha_bridge
from pygmy_http import auth, pairing, rpc
from tools import camera as camera_tools, requests

MAX_BODY = 1 << 20
MAX_UPLOAD = 100 << 20
APP_PAGE = Path(__file__).resolve().parents[1] / "app.html"
STATIC = {"/sw.js": ("text/javascript; charset=utf-8", "sw.js"),
          "/manifest.json": ("application/manifest+json", "manifest.json"),
          "/icon-192.png": ("image/png", "icon-192.png"),
          "/icon-512.png": ("image/png", "icon-512.png")}


def content_length(h):
    """The declared size of the body, -1 when missing or not a number."""
    try:
        return int(h.headers.get("Content-Length", ""))
    except ValueError:
        return -1


# --- GET: the app ---

def static_file(h):
    """PWA files: no data in them, no token."""
    h.close_connection = True
    ctype, name = STATIC[h.path]
    return h.send_bytes(ctype, APP_PAGE.with_name(name).read_bytes())


def home(h):
    """The bare address typed in a browser opens the app (a browser keeps the #k=... part through a redirect)."""
    h.close_connection = True
    h.send_response(302)
    h.send_header("Location", "/app")
    h.send_header("Content-Length", "0")
    h.end_headers()


def app_page(h):
    """Static page, no data in it: everything it shows needs the bearer token."""
    h.close_connection = True
    return h.send_bytes("text/html; charset=utf-8", APP_PAGE.read_bytes())


def photo(h, photo_id):
    """No bearer here: a phone opens this link, so the unguessable short-lived id is the credential."""
    h.close_connection = True
    found = h.app.photos.get(photo_id)
    if found is None or found[0] <= time.time():
        return h.reply(404)
    h.send_plain(found[1], ("Content-Type", "image/jpeg"))


def model_file(h, rest):
    """/requests/<id>/file: the phone's model for Orca-Cad, bearer only."""
    if not h.path.endswith("/file"):
        return auth.refuse(h)
    rid = rest.removesuffix("/file")
    h.close_connection = True
    if h.machine() is None:
        return h.reply(401)
    row = h.app.db.execute("SELECT r.file_name, m.data FROM models m JOIN print_requests r ON r.id = m.request_id "
                           "WHERE m.request_id=?", (int(rid),)).fetchone() if rid.isdigit() else None
    if row is None:
        return h.reply(404)
    h.send_plain(row[1], ("Content-Type", "application/octet-stream"),
                 ("Content-Disposition", f'attachment; filename="{row[0]}"'))


# --- GET: the camera ---

def camera_frame(h, rest):
    """One JPEG for the phone page (bearer); the light is left as it is."""
    app, alias = h.app, rest.partition("?")[0]
    h.close_connection = True
    if h.machine() is None:
        return h.reply(401)
    if alias not in app.cfg["printers"]:
        return h.reply(404)
    try:
        jpeg = camera_tools.capture_jpeg(app, app.cfg["printers"][alias])
    except ToolError:
        return h.reply(502)
    h.send_bytes("image/jpeg", jpeg)


def stream(h, rest):
    """Camera for Obico and Home Assistant: /stream/<printer>/<token> is MJPEG, .../<token>.jpg one frame.

    Those clients cannot send the bearer, so a separate long token (PYGMY_STREAM_TOKEN) is the credential.
    """
    app = h.app
    alias, _, rest = rest.partition("/")
    h.close_connection = True
    token, still = rest.removesuffix(".jpg"), rest.endswith(".jpg")
    want = app.cfg.get("stream_token", "")
    if len(want) < 16 or not hmac.compare_digest(token.encode(), want.encode()):
        return h.reply(401)
    if alias not in app.cfg["printers"]:
        return h.reply(404)
    try:
        feed = camera_tools.feed_of(app, alias)
        jpeg = feed.latest()
    except (ToolError, camera.CameraError):
        return h.reply(502)
    if still:
        return h.send_bytes("image/jpeg", jpeg)
    h.send_response(200)
    h.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    last = None
    try:
        while True:
            if jpeg is not last:
                h.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                              + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                h.wfile.flush()
                last = jpeg
            time.sleep(0.5)
            jpeg = feed.latest(max_age_s=1.0)
    except (OSError, camera.CameraError):
        pass  # Client gone or camera lost: the viewer reconnects.


# --- Home Assistant ---

def ha_get(h, _rest):
    """Polled by the Home Assistant integration (bearer): topic store, photos, events."""
    app = h.app
    if h.machine() is None:
        h.close_connection = True
        return h.reply(401, {"error": "missing or wrong key: pair this device again"})
    refused = ha_bridge.ha_refusal(app)
    if refused:
        return h.reply(503, {"error": refused})
    if app.ha is None:
        return h.reply(503, {"error": "Pygmy is still starting"})
    url = urllib.parse.urlsplit(h.path)
    try:
        since = int(urllib.parse.parse_qs(url.query).get("since", [""])[0] or -1)
    except ValueError:
        return h.reply(400, {"error": "since must be a whole number"})
    if url.path == "/ha/snapshot":
        app.request.host = h.headers.get("Host", "")  # the RTSP address falls back to the one the client used
        return h.reply(200, ha_bridge.ha_snapshot(app, since))
    if url.path == "/ha/events":
        return h.reply(200, ha_bridge.ha_events(app, since))
    if url.path.startswith("/ha/photo/"):
        return ha_photo(h, url.path.removeprefix("/ha/photo/"))
    return h.reply(404, {"error": "unknown /ha endpoint"})


def ha_photo(h, alias):
    if alias not in h.app.cfg["printers"]:
        return h.reply(404, {"error": f"no printer {alias}"})
    jpeg = ha_bridge.ha_photo(h.app, alias)
    if jpeg is None:
        return h.reply(404, {"error": "no photo yet"})
    h.send_plain(jpeg, ("Content-Type", "image/jpeg"))


def ha_command(h, msg):
    app = h.app
    refused = ha_bridge.ha_refusal(app)
    if refused:
        return h.reply(503, {"error": refused})
    topic, payload = (msg.get("topic"), msg.get("payload")) if isinstance(msg, dict) else (None, None)
    if not isinstance(topic, str) or not isinstance(payload, (str, int, float)):
        return h.reply(400, {"error": "body must be {\"topic\": str, \"payload\": str}"})
    if app.ha is None:
        return h.reply(503, {"error": "Pygmy is still starting"})
    why = app.ha.handle(topic, str(payload))
    return h.reply(400, {"error": why}) if why else h.reply(200, {"ok": True})


def ha_accessories(h, msg):
    refused = ha_bridge.ha_refusal(h.app)
    if refused:
        return h.reply(503, {"error": refused})
    try:
        h.app.acc.post(msg)
    except ValueError as err:
        return h.reply(400, {"error": str(err)})
    return h.reply(200, {"ok": True})


# --- PUT: files from the phone ---

def put_model(h, length):
    """/model/<printer>/<file name>[?engine=&slot=&choices=&draft=1]"""
    alias, name, engine, slot, choices = rpc.parse_model_put(h.path)
    draft = urllib.parse.parse_qs(h.path.partition("?")[2]).get("draft") == ["1"]
    return requests.upload_model(h.app, alias, name, h.rfile.read(length), engine=engine, slot=slot, choices=choices, draft=draft)


def put_upload(h, length):
    """/upload/<file name>: a sliced file, ready to print."""
    return requests.upload_file(h.app, h.path.removeprefix("/upload/"), h.rfile.read(length))


# --- POST: JSON-RPC, on every path without a route of its own ---

def json_rpc(h, msg, machine):
    app = h.app
    app.app_call.on = h.headers.get("X-Pygmy-App") == "1"
    app.request.host = h.headers.get("Host", "")
    app.request.machine = machine
    response = rpc.dispatch(app, msg)
    h.reply(202) if response is None else h.reply(200, response)


def log_call(app, machine, msg):
    if isinstance(msg, dict) and msg.get("method") == "tools/call":
        name = (msg.get("params") or {}).get("name") if isinstance(msg.get("params"), dict) else None
        if name != "status":  # The phone page polls status every 2 s.
            print(f"{machine} tools/call {name if name in app.tools or name in app.app_tools else '?'}", file=sys.stderr, flush=True)


# --- The tables ---

GET_PAGES = {"/": home, "/app": app_page}  # the query does not count
GET_UNDER = (  # prefix -> fn(h, rest of the path); each checks its own credential
    ("/pair/request/", pairing.pair_poll),
    ("/ha/", ha_get),
    ("/camera/", camera_frame),
    ("/stream/", stream),
    ("/requests/", model_file),
    ("/photo/", photo),
)
PUT_UNDER = (("/model/", put_model), ("/upload/", put_upload))  # bearer and control mode; fn(h, length) -> the answer
POST_OPEN = {"/pair": pairing.pair, "/pair/request": pairing.pair_request}  # no bearer
POST_HA = {"/ha/command": ha_command, "/ha/accessories": ha_accessories}  # bearer; fn(h, message)


def get(h):
    if h.path in STATIC:
        return static_file(h)
    page = GET_PAGES.get(h.path.split("?")[0])
    if page:
        return page(h)
    for prefix, route in GET_UNDER:
        if h.path.startswith(prefix):
            return route(h, h.path.removeprefix(prefix))
    return auth.refuse(h)


def put(h):
    h.close_connection = True
    machine = h.machine()
    if machine is None:
        return h.reply(401)
    route = next((fn for prefix, fn in PUT_UNDER if h.path.startswith(prefix)), None)
    if not h.app.cfg.get("control") or route is None:
        return h.reply(404)
    length = content_length(h)
    if not 0 < length <= MAX_UPLOAD:
        return h.reply(413)
    print(f"{machine} upload", file=sys.stderr, flush=True)
    try:
        result = route(h, length)
    except ToolError as err:
        return h.reply(400, {"errore": str(err)})
    h.reply(200, result)


def post(h):
    if h.path in POST_OPEN:
        return POST_OPEN[h.path](h)
    machine = h.machine()
    if machine is None:
        h.close_connection = True
        return h.reply(401, {"error": "missing or wrong key: pair this device again"} if h.path in POST_HA else None)
    length = content_length(h)
    if not 0 <= length <= MAX_BODY:
        h.close_connection = True
        return h.reply(413)
    try:
        msg = json.loads(h.rfile.read(length))
    except ValueError:
        return h.reply(400, rpc.rpc_error(None, -32700, "JSON non valido"))
    log_call(h.app, machine, msg)
    if h.path in POST_HA:
        return POST_HA[h.path](h, msg)
    json_rpc(h, msg, machine)
