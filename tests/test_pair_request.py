"""Pairing requests: Home Assistant asks, the Pygmy app allows or denies."""
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pygmy"))
import devices  # noqa: E402
import server  # noqa: E402

BUILTIN = ["imac", "mini"]


def memdb():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")
    return db


def aid(now=None):
    return devices.pending(now)[0]["id"]


class Requests(unittest.TestCase):
    def setUp(self):
        devices.PENDING.clear()
        devices.FAILS.clear()
        devices.REQUESTS.clear()
        devices.REQUEST_TIMES.clear()
        devices.CACHE[0] = None

    def test_request_then_allow_gives_key_once(self):
        db = memdb()
        rid = devices.request("Home Assistant", "192.0.2.5", now=100)
        self.assertEqual(devices.poll(rid, now=101), {"state": "pending"})
        self.assertEqual(devices.pending(now=101)[0]["ip"], "192.0.2.5")
        devices.answer(db, aid(102), True, BUILTIN, now=102)
        out = devices.poll(rid, now=103)
        self.assertEqual(out["state"], "allowed")
        self.assertEqual(devices.check(db, out["key"]), "Home Assistant")
        self.assertEqual(devices.poll(rid, now=104), {"state": "expired"})

    def test_deny(self):
        db = memdb()
        rid = devices.request("Home Assistant", "192.0.2.5", now=100)
        devices.answer(db, aid(101), False, BUILTIN, now=101)
        self.assertEqual(devices.poll(rid, now=102), {"state": "denied"})
        self.assertEqual(devices.listing(db, []), [])

    def test_expiry(self):
        db = memdb()
        rid = devices.request("Home Assistant", "192.0.2.5", now=100)
        a = aid(101)
        self.assertEqual(devices.poll(rid, now=221), {"state": "expired"})
        with self.assertRaisesRegex(ValueError, "this request expired: start again from Home Assistant"):
            devices.answer(db, a, True, BUILTIN, now=221)

    def test_pending_limit(self):
        for _ in range(3):
            devices.request("Home Assistant", "192.0.2.5", now=100)
        with self.assertRaisesRegex(ValueError, "too many pending requests: answer them in the Pygmy app first"):
            devices.request("Home Assistant", "192.0.2.5", now=101)

    def test_rate_limit(self):
        db = memdb()
        for i in range(10):
            devices.request("Home Assistant", "192.0.2.5", now=100 + i)
            devices.answer(db, aid(100 + i), False, BUILTIN, now=100 + i)
        with self.assertRaisesRegex(ValueError, "too many requests: try again in a few minutes"):
            devices.request("Home Assistant", "192.0.2.5", now=111)
        devices.request("Home Assistant", "192.0.2.5", now=800)  # the window moved on

    def test_allow_replaces_existing_device(self):
        db = memdb()
        k1 = devices.redeem(devices.add(db, "Home Assistant", BUILTIN, "http://x.example", now=1)["code"], now=2)
        self.assertEqual(devices.check(db, k1), "Home Assistant")
        rid = devices.request("home assistant", "192.0.2.5", now=100)
        devices.answer(db, aid(101), True, BUILTIN, now=101)
        self.assertIsNone(devices.check(db, k1))
        self.assertIsNone(devices.cached_check(k1))
        k2 = devices.poll(rid, now=102)["key"]
        self.assertEqual(devices.check(db, k2), "home assistant")
        self.assertEqual(len(devices.listing(db, [])), 1)

    def test_builtin_name_refused(self):
        devices.request("IMAC", "192.0.2.5", now=100)
        with self.assertRaisesRegex(ValueError, "IMAC"):
            devices.answer(memdb(), aid(101), True, BUILTIN, now=101)

    def test_cannot_replace_approving_device(self):
        db = memdb()
        devices.add(db, "Home Assistant", BUILTIN, "http://x.example", now=1)
        devices.request("home assistant", "192.0.2.5", now=100)
        with self.assertRaisesRegex(ValueError, "you can't replace the device you are using: remove it first or use another name"):
            devices.answer(db, aid(101), True, BUILTIN, me="Home Assistant", now=101)
        self.assertEqual(len(devices.listing(db, [])), 1)

    def test_unknown_and_double_answer(self):
        db = memdb()
        self.assertIsNone(devices.poll("nope"))
        with self.assertRaisesRegex(ValueError, "unknown request"):
            devices.answer(db, "nope", True, BUILTIN)
        devices.request("Home Assistant", "192.0.2.5", now=100)
        a = aid(101)
        devices.answer(db, a, False, BUILTIN, now=101)
        with self.assertRaisesRegex(ValueError, "already answered"):
            devices.answer(db, a, True, BUILTIN, now=102)


class RequestsHttp(unittest.TestCase):
    def setUp(self):
        devices.PENDING.clear()
        devices.REQUESTS.clear()
        devices.REQUEST_TIMES.clear()
        devices.CACHE[0] = None
        server.CFG.update(printers={"a1": 1}, tokens={"ha": "t" * 40}, control=False)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = str(Path(tmp.name) / "state.db")
        db = server.LockedDB(sqlite3.connect(path, check_same_thread=False))
        db.executescript(server.SCHEMA)
        for patch in (mock.patch.object(server, "DB", db), mock.patch.object(server, "DB_PATH", path)):
            patch.start()
            self.addCleanup(patch.stop)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PYGMY_HA_MQTT_HOST", None)
        self.db = db
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, data=data), timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def set_mode(self, mode):
        self.db.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'ha_mode', ?)", (mode,))
        self.db.commit()

    def test_http_request_refused_unless_integration(self):
        self.set_mode("mqtt")
        self.assertEqual(self.call("/pair/request", {}),
                         (503, {"error": "Home Assistant is set to MQTT in Pygmy settings"}))
        self.set_mode("off")
        self.assertEqual(self.call("/pair/request", {})[1], {"error": "Home Assistant is off in Pygmy settings"})

    def test_http_flow(self):
        self.set_mode("integration")
        with mock.patch.object(server.notify, "dispatch") as dispatch:
            code, out = self.call("/pair/request", {"name": "My HA"})
            self.assertEqual(code, 200)
            rid = out["request"]
            for _ in range(100):
                if dispatch.called:
                    break
                threading.Event().wait(0.05)
        dispatch.assert_called_once()
        self.assertEqual(dispatch.call_args.args[1:], ("My HA wants to connect",
                         "My HA (127.0.0.1) wants to connect to Pygmy. Open the app to allow it.", "/app"))
        self.assertEqual(self.call("/pair/request/" + rid), (200, {"state": "pending"}))
        pairs = json.loads(server.APP_TOOLS["pair_requests"][0]({})[0]["text"])
        self.assertEqual(pairs[0]["ip"], "127.0.0.1")
        server.APP_TOOLS["pair_answer"][0]({"id": pairs[0]["id"], "allow": True})
        code, out = self.call("/pair/request/" + rid)
        self.assertEqual(out["state"], "allowed")
        self.assertEqual(devices.check(self.db, out["key"]), "My HA")

    def test_status_never_exposes_poll_token(self):
        self.set_mode("integration")
        with mock.patch.object(server.notify, "dispatch"):
            token = self.call("/pair/request", {})[1]["request"]
        self.assertNotIn(token, server.APP_TOOLS["pair_requests"][0]({})[0]["text"])
        self.assertNotIn(token, json.dumps(devices.pending()))
        self.assertEqual(self.call("/pair/request/" + devices.pending()[0]["id"]), (404, {"error": "unknown request"}))

    def test_http_bad_body(self):
        self.set_mode("integration")
        err = {"error": 'body must be {"name": str}'}
        for raw in (b"not json", b"[1]", json.dumps({"name": "x" * 2000}).encode()):
            req = urllib.request.Request(self.base + "/pair/request", data=raw)
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=5)
            self.assertEqual(ctx.exception.code, 400)
            self.assertEqual(json.loads(ctx.exception.read()), err)
        self.assertEqual((devices.pending(), devices.REQUEST_TIMES), ([], []))

    def test_http_bad_name_and_default(self):
        self.set_mode("integration")
        with mock.patch.object(server.notify, "dispatch"):
            self.assertEqual(self.call("/pair/request", {"name": ""})[0], 400)
            self.assertEqual(self.call("/pair/request", {})[0], 200)
        self.assertEqual(devices.pending()[0]["name"], "Home Assistant")

    def test_http_unknown_request_404(self):
        self.assertEqual(self.call("/pair/request/nope"), (404, {"error": "unknown request"}))


if __name__ == "__main__":
    unittest.main()
