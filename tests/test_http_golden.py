"""What every HTTP route answers: status, headers in order, body, and whether the connection stays open.

The routes, codes and headers are a contract with the installed apps, Home Assistant, go2rtc and Obico.
After a wanted change, rewrite tests/data/http_golden.json with: python tests/test_http_golden.py
"""
import sqlite3
import contextlib
import gzip
import hashlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
from http.client import HTTPResponse
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import ROOT, server, set_ha_mode  # noqa: E402
import camera  # noqa: E402
import devices  # noqa: E402
import notify  # noqa: E402
import spaghetti  # noqa: E402
from errors import ToolError  # noqa: E402
from ha import mqtt  # noqa: E402
from pygmy_http import routes  # noqa: E402
from test_commands_golden import JPEG, NOW, text, world  # noqa: E402
from test_files_golden import DeadFeed, uploaded_3mf  # noqa: E402

GOLDEN = Path(__file__).resolve().parent / "data" / "http_golden.json"
TOKEN, STREAM = "t" * 40, "s" * 20
AUTH = {"Authorization": "Bearer " + TOKEN}
APP = {**AUTH, "X-Pygmy-App": "1"}
WRONG = {"Authorization": "Bearer " + "x" * 40}
FILES = {(ROOT / "src" / "pygmy" / name).read_bytes(): name for name in ("app.html", "sw.js", "manifest.json", "icon-192.png", "icon-512.png")}


class Film:
    """A camera that gives these frames, then is lost: the MJPEG stream ends by itself."""

    def __init__(self, *frames):
        self.frames = list(frames)

    def latest(self, **_):
        if not self.frames:
            raise camera.CameraError("lost")
        return self.frames.pop(0)


def shown(body, tools):
    """A short body as it is, a file by its name (so an edit of the page is not a change here), the rest by its digest."""
    if body in FILES:
        return {"file": FILES[body]}
    if body == tools:
        return {"file": "tools/list"}
    try:
        return body.decode() if len(body) < 400 else {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}
    except UnicodeDecodeError:
        return {"hex": body.hex()} if len(body) < 400 else {"sha256": hashlib.sha256(body).hexdigest(), "bytes": len(body)}


def exchange(port, method, path, headers, body, length):
    """(response, raw body, still open). Sent by hand: a client library would add its own headers."""
    head = {"Host": "pygmy.test", **headers}
    if length is None and body is not None:
        length = len(body)
    if length is not None:
        head["Content-Length"] = length
    with socket.create_connection(("127.0.0.1", port), timeout=20) as sock:
        sock.sendall("\r\n".join([f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in head.items()), "", ""]).encode() + (body or b""))
        resp = HTTPResponse(sock, method=method)
        resp.begin()
        raw = resp.read()
        try:  # a second request is answered only when the connection was kept
            sock.sendall(b"GET / HTTP/1.1\r\nHost: pygmy.test\r\n\r\n")
            still_open = bool(sock.recv(1))
        except OSError:
            still_open = False
        resp.close()
    return resp, raw, still_open


def dump():
    """[[request, answer], ...]"""
    steps, log = [], io.StringIO()

    def note(what, result):
        steps.append([what, json.loads(json.dumps(result))])

    def ask(method, path, headers=None, body=None, length=None, port=None, label=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        resp, raw, still_open = exchange(port or main, method, path, headers or {}, body, length)
        got = resp.getheaders()
        zipped = resp.getheader("Content-Encoding") == "gzip"
        declared = resp.getheader("Content-Length")
        if method != "HEAD" and declared is not None and int(declared) != len(raw):
            raise AssertionError(f"{path}: Content-Length {declared}, body {len(raw)}")
        plain = gzip.decompress(raw) if zipped else raw
        tools = json.dumps(server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})).encode()
        answer = shown(plain, tools)
        stdlib = resp.status == 501  # its page is worded by Python, not by Pygmy
        # The size of a compressed body, or of a file, is not the contract: it was checked against the body above.
        loose = zipped or stdlib or (isinstance(answer, dict) and "file" in answer)
        note([method, path, label or "", *sorted(headers or {})],
             {"status": f"{resp.status} {resp.reason}", "open": still_open, "body": "" if stdlib else answer,
              "headers": [[k, "*" if k in ("Date", "Server") or (k == "Content-Length" and loose) else v] for k, v in got]})
        return plain

    def rpc(label, method, params=None, headers=AUTH, path="/", **more):
        msg = {"jsonrpc": "2.0", "id": 1, "method": method, **({} if params is None else {"params": params}), **more}
        return ask("POST", path, headers, msg, label=label)

    def action(alias, name, value, key):
        if name == "stop":
            raise ToolError("printer is idle")

    def forget():
        for shared in (devices.PENDING, devices.REQUESTS, devices.REQUEST_TIMES, devices.FAILS):
            shared.clear()
        devices.CACHE[0] = None

    @contextlib.contextmanager
    def listening(handler):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            yield httpd.server_address[1]
        finally:
            httpd.shutdown()
            httpd.server_close()

    forget()
    told = mock.Mock()
    with tempfile.TemporaryDirectory() as tmp, world(tmp) as (kit, links, _clock, _sent), \
            mock.patch.object(notify, "dispatch", told), mock.patch("secrets.randbelow", lambda n: 123456), \
            mock.patch("secrets.token_hex", lambda n=32: "ab" * n), \
            contextlib.redirect_stderr(log), listening(server.Handler) as main, listening(server.StreamOnlyHandler) as lan:
        kit.cfg.update(tokens={"iphone": TOKEN}, stream_token=STREAM)
        os.environ.update(PYGMY_RTSP_USER="cam", PYGMY_RTSP_PASS="pw")  # world() puts the environment back; the RTSP host is the Host header
        path = str(Path(tmp) / "state.db")

        # --- Pages and files, no key ---
        for path_ in ("/", "/?x=1", "/app", "/app?x=1", "/sw.js", "/manifest.json", "/icon-192.png", "/icon-512.png"):
            ask("GET", path_)
        for path_ in ("/", "/app", "/sw.js", "/icon-192.png"):
            ask("GET", path_, {"Accept-Encoding": "gzip, br"})
        for headers in ({}, WRONG, AUTH):  # 401 without a good key, 405 with it
            for path_ in ("/sw.js?x=1", "/icon-64.png", "/app/", "/etc/passwd", "/mcp", "/pair", "/pair/request", "/requests/1", "/ha", "/upload/x"):
                ask("GET", path_, headers)
            ask("DELETE", "/", headers)
            ask("PUT", "/nowhere", headers, length=3)
            for method in ("HEAD", "OPTIONS", "PATCH"):
                ask(method, "/", headers)
        ask("GET", "/mcp", {"Authorization": TOKEN})
        ask("GET", "/mcp", {"Authorization": "bearer " + TOKEN})

        # --- Photos ---
        kit.photos.update(fresh=(NOW + 60, JPEG), stale=(NOW, JPEG))
        for path_ in ("/photo/fresh", "/photo/stale", "/photo/none", "/photo/", "/photo/fresh?x=1"):
            ask("GET", path_)

        # --- Camera and streams ---
        for headers in ({}, WRONG, AUTH):
            ask("GET", "/camera/a1", headers)
        for path_ in ("/camera/a1?t=1", "/camera/nobody", "/camera/"):
            ask("GET", path_, AUTH)
        for port in (main, lan):
            where = "lan" if port == lan else "main"
            for path_ in (f"/stream/a1/{STREAM}.jpg", f"/stream/nobody/{STREAM}", "/stream/a1/wrong", "/stream/a1", "/stream/"):
                ask("GET", path_, port=port, label=where)
            kit.feeds["a1"] = Film(JPEG, b"second", b"third")
            ask("GET", f"/stream/a1/{STREAM}", port=port, label=where)
            kit.feeds["p1"] = DeadFeed()
            ask("GET", f"/stream/p1/{STREAM}", port=port, label=where + ", no camera")
            kit.feeds["a1"] = Film(*[JPEG] * 9)
        ask("GET", "/camera/p1", AUTH, label="no camera")
        kit.cfg["stream_token"] = "short"
        ask("GET", "/stream/a1/short", label="the token is too short to count")
        for path_ in ("/", "/app", "/sw.js", "/camera/a1", "/ha/snapshot", "/photo/fresh", "/pair/request/x", "/requests/1/file"):
            ask("GET", path_, AUTH, port=lan)
        for method in ("POST", "PUT", "DELETE"):
            for path_ in ("/", "/pair", "/ha/command", "/upload/x"):
                ask(method, path_, AUTH, length=0, port=lan)
        nonce = spaghetti.stash(JPEG)
        for label in ("once", "twice"):
            ask("GET", f"/obico/{nonce}.jpg", port=lan, label=label)
        ask("GET", "/obico/nothing.jpg", port=lan)
        ask("GET", f"/obico/{spaghetti.stash(JPEG)}.jpg", port=main)

        # --- Pairing ---
        for label, raw in (("no body", None), ("bad JSON", b"nope"), ("not an object", b"[1]"), ("wrong code", b'{"code": "000000"}')):
            ask("POST", "/pair", body=raw, label=label)
        ask("POST", "/pair", length=1025, label="too long")
        ask("POST", "/pair/request", body={"name": "HA"}, label="no database")
        kit.db_path = path
        with contextlib.closing(sqlite3.connect(path)) as db:
            added = devices.add(db, "Tablet", ["iphone"], "http://pygmy.test")
        key = json.loads(ask("POST", "/pair", body={"code": added["code"]}))["key"]
        ask("POST", "/pair?x=1", body={"code": added["code"]}, label="only the bare path")
        devices.CACHE[0] = None  # after a restart the first key check reads the database
        for label in ("from the database", "from memory"):
            ask("GET", "/camera/p2", {"Authorization": "Bearer " + key}, label=label)
        for mode in ("off", "mqtt", "integration"):
            set_ha_mode(kit, mode)
            ask("POST", "/pair/request", body={"name": "HA"}, label=mode)
        for label, raw in (("no body", None), ("bad JSON", b"nope"), ("not an object", b"[1]"), ("empty name", b'{"name": ""}'), ("default name", b"{}")):
            ask("POST", "/pair/request", body=raw, label=label)
        ask("POST", "/pair/request", length=1025, label="too long")
        rid = json.loads(ask("POST", "/pair/request", body={"name": " My HA "}))["request"]
        ask("POST", "/pair/request", body={"name": "a fourth"}, label="too many pending")
        ask("GET", "/pair/request/" + rid)
        with contextlib.closing(sqlite3.connect(path)) as db:
            devices.answer(db, devices.pending()[-1]["id"], True, ["iphone"])
        for label in ("allowed", "handed over once"):
            ask("GET", "/pair/request/" + rid, label=label)
        ask("GET", "/pair/request/unknown")
        devices.REQUEST_TIMES.extend([NOW] * devices.MAX_REQUESTS)
        ask("POST", "/pair/request", body={"name": "HA"}, label="too many")

        # --- Home Assistant ---
        command, view = {"topic": "pygmy/a1/cmd/pause", "payload": "PRESS"}, {"entities": [], "states": {}}
        for headers in ({}, WRONG):
            for path_ in ("/ha/snapshot", "/ha/events", "/ha/photo/a1", "/ha/none"):
                ask("GET", path_, headers)
            for path_ in ("/ha/command", "/ha/accessories", "/ha/none"):
                ask("POST", path_, headers, length=0)
        for label in ("starting", "off", "mqtt", "integration"):
            if label != "starting":
                set_ha_mode(kit, label)
                kit.ha = mqtt.HaBridge(None, None, None, None, ["a1"], lambda a: {}, action)
            for path_ in ("/ha/snapshot", "/ha/events", "/ha/none"):
                ask("GET", path_, AUTH, label=label)
            ask("POST", "/ha/command", AUTH, command, label=label)
            ask("POST", "/ha/accessories", AUTH, view, label=label)
        ask("GET", "/ha/photo/a1", AUTH, label="no photo yet")
        kit.ha.put("homeassistant/sensor/x/config", json.dumps({"name": "x"}), retain=True)
        kit.ha.put("pygmy/a1/state", '{"progress": 3}')
        kit.ha.put("pygmy/a1/event", json.dumps({"event_type": "finished", "title": "T", "message": "M" * 1500}))
        kit.ha.put("pygmy/a1/photo", b"\xff\xd8jpeg", retain=True)
        for path_ in ("/ha/snapshot", "/ha/snapshot?since=2", "/ha/snapshot?since=x", "/ha/events", "/ha/events?since=", "/ha/events?since=99", "/ha/photo/a1",
                      "/ha/photo/a1?since=1", "/ha/photo/nobody", "/ha/"):
            ask("GET", path_, AUTH)
        ask("GET", "/ha/events", {**AUTH, "Accept-Encoding": "gzip"})
        for body in ([], {}, {"topic": "pygmy/a1/cmd/pause"}, {"topic": 1, "payload": "x"}, {"topic": "pygmy/a1/cmd/nope", "payload": 1},
                     {"topic": "pygmy/a1/cmd/stop", "payload": "PRESS"}):
            ask("POST", "/ha/command", AUTH, body, label=json.dumps(body))
        for body in ([], {"results": 1}):
            ask("POST", "/ha/accessories", AUTH, body, label=json.dumps(body))
        for path_ in ("/ha/command", "/ha/accessories"):
            ask("POST", path_, AUTH, b"nope", label="bad JSON")

        # --- The model of a request ---
        kit.db.execute("INSERT INTO print_requests (id, printer, url, created, file_name) VALUES (5, 'a1', '', 0, 'cube.stl')")
        kit.db.execute("INSERT INTO models VALUES (5, ?)", (b"solid cube",))
        for headers in ({}, WRONG, AUTH):
            ask("GET", "/requests/5/file", headers)
        for path_ in ("/requests/6/file", "/requests/x/file", "/requests/file", "/requests/5/file?x=1"):
            ask("GET", path_, AUTH)

        # --- Uploads ---
        for path_ in ("/upload/a.gcode.3mf", "/model/a1/a.stl"):
            ask("PUT", path_, length=3)
            for length in (None, 0, -1, "x", routes.MAX_UPLOAD + 1):
                ask("PUT", path_, AUTH, length=length, label=str(length))
        ask("PUT", "/upload/mine.gcode.3mf", AUTH, uploaded_3mf())
        ask("PUT", "/upload/bad.gcode.3mf", AUTH, b"not a zip")
        ask("PUT", "/upload/bad.txt", AUTH, b"text")
        ask("PUT", "/model/a1/my%20cube.stl", AUTH, b"solid cube")
        ask("PUT", "/model/a1/draft.stl?draft=1", AUTH, b"solid cube")
        for path_ in ("/model/nobody/a.stl", "/model/a1/a.exe", "/model/a1", "/model/a1/a.stl?choices=nope", "/model/a1/a.stl?choices=[1]", "/model/a1/a.stl?engine=other"):
            ask("PUT", path_, AUTH, b"solid cube")

        # --- JSON-RPC, on any other path ---
        for headers in ({}, WRONG):
            ask("POST", "/", headers, length=0)
        for length in (None, -1, "x", routes.MAX_BODY + 1):
            ask("POST", "/", AUTH, length=length, label=str(length))
        for label, raw in (("empty", b""), ("bad JSON", b"{"), ("not UTF-8", b"\xff\xfe\xfa"), ("a batch", b"[]"), ("a number", b"1"), ("no method", b'{"id": 1}')):
            ask("POST", "/", AUTH, raw, label=label)
        ask("POST", "/", AUTH, {"jsonrpc": "2.0", "method": "notifications/initialized"}, label="a notification")
        rpc("initialize", "initialize", {"protocolVersion": "2024-11-05"})
        rpc("initialize, no version", "initialize")
        rpc("ping", "ping", path="/mcp")
        rpc("ping", "ping", path="/anything?x=1")
        rpc("params not an object", "ping", [1])
        rpc("unknown method", "resources/list")
        rpc("tools/list", "tools/list")
        rpc("tools/list, gzip", "tools/list", headers={**AUTH, "Accept-Encoding": "gzip"})
        for label, params, headers in (
                ("a tool", {"name": "queue_list", "arguments": {"printer": "a1"}}, AUTH),
                ("status, not logged", {"name": "status", "arguments": {"printer": "a1"}}, AUTH),
                ("camera_urls use the Host", {"name": "camera_urls", "arguments": {"printer": "p2"}}, APP),
                ("a refusal", {"name": "queue_list", "arguments": {"printer": "nobody"}}, AUTH),
                ("no printer", {"name": "status", "arguments": {}}, AUTH),
                ("arguments not an object", {"name": "status", "arguments": 1}, AUTH),
                ("no such tool", {"name": "nope", "arguments": {"printer": "a1"}}, AUTH),
                ("app tool, an agent", {"name": "device_list", "arguments": {"printer": "a1"}}, AUTH),
                ("app tool, the app", {"name": "device_list", "arguments": {"printer": "a1"}}, APP),
                ("no name", {}, AUTH), ("no params", None, AUTH)):
            rpc(label, "tools/call", params, headers)

        # --- Without control mode ---
        kit.cfg["control"] = False
        ask("PUT", "/upload/a.gcode.3mf", AUTH, length=3, label="read only")
        ask("PUT", "/model/a1/a.stl", AUTH, length=3, label="read only")
        rpc("read only", "tools/list")
        rpc("read only", "tools/call", {"name": "pause", "arguments": {"printer": "a1"}})
        for thread in threading.enumerate():  # the alerts of the pairing requests
            if getattr(thread, "_target", None) is told:
                thread.join(10)
        note("told", sorted([*call.args[1:]] for call in told.call_args_list))
        note("log", log.getvalue().splitlines())
    forget()
    return steps


class HttpGolden(unittest.TestCase):
    maxDiff = None

    def test_every_route_answers_the_same(self):
        golden, now = json.loads(GOLDEN.read_text(encoding="utf-8")), json.loads(text(dump()))
        for want, got in zip(golden, now):
            self.assertEqual(want, got)
        self.assertEqual(len(golden), len(now))


if __name__ == "__main__":
    steps = dump()
    GOLDEN.write_text(text(steps), encoding="utf-8")
    print(f"wrote {GOLDEN}")
