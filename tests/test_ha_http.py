"""The /ha endpoints a native Home Assistant integration polls."""
import json
import os
import sqlite3
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))
from pygmy import ha_mqtt, server  # noqa: E402

TOKEN = "t" * 40


class HaHttpTest(unittest.TestCase):
    def setUp(self):
        server.CFG.update(printers={"a1": 1}, tokens={"ha": TOKEN}, control=False)
        self.actions = []
        self.bridge = ha_mqtt.HaBridge(None, None, None, None, ["a1"], lambda a: {}, self.run_action)
        old = server.HA
        server.HA = self.bridge
        self.addCleanup(setattr, server, "HA", old)
        db = server.LockedDB(sqlite3.connect(":memory:", check_same_thread=False))  # ha_mode reads settings
        db.executescript(server.SCHEMA)
        patch = mock.patch.object(server, "DB", db)
        patch.start()
        self.addCleanup(patch.stop)
        env = mock.patch.dict("os.environ")
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PYGMY_HA_MQTT_HOST", None)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def run_action(self, alias, action, value, key):
        self.actions.append((alias, action, value))
        if action == "stop":
            raise server.ToolError("printer is idle")

    def call(self, path, token=TOKEN, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.base + path, data=data)
        if token:
            req.add_header("Authorization", "Bearer " + token)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, resp.headers.get("Content-Type"), resp.read()
        except urllib.error.HTTPError as err:
            return err.code, err.headers.get("Content-Type"), err.read()

    def js(self, path, **kw):
        code, _ctype, raw = self.call(path, **kw)
        return code, json.loads(raw)

    def test_snapshot_full(self):
        self.bridge.put("homeassistant/sensor/x/config", json.dumps({"name": "x"}), retain=True)
        self.bridge.put("pygmy/a1/state", '{"progress": 3}')
        code, data = self.js("/ha/snapshot")
        self.assertEqual(code, 200)
        self.assertEqual(data["configs"], {"homeassistant/sensor/x/config": {"name": "x"}})
        self.assertEqual(data["states"], {"pygmy/a1/state": '{"progress": 3}'})
        self.assertEqual(data["seq"], self.bridge.seq)

    def test_delta_removal(self):
        self.bridge.put("homeassistant/sensor/x/config", "{}", retain=True)
        self.bridge.put("pygmy/a1/state", "1")
        seq = self.js("/ha/snapshot")[1]["seq"]
        self.bridge.put("homeassistant/sensor/x/config", "", retain=True)
        _, data = self.js(f"/ha/snapshot?since={seq}")
        self.assertEqual(data["configs"], {"homeassistant/sensor/x/config": None})
        self.assertEqual(data["states"], {})

    def test_photo_placeholder_and_endpoint(self):
        self.assertEqual(self.js("/ha/photo/a1"), (404, {"error": "no photo yet"}))
        self.bridge.put("pygmy/a1/photo", b"\xff\xd8jpeg", retain=True)
        _, data = self.js("/ha/snapshot")
        self.assertEqual(data["states"]["pygmy/a1/photo"], f"photo:{self.bridge.changed['pygmy/a1/photo']}")
        code, ctype, raw = self.call("/ha/photo/a1")
        self.assertEqual((code, ctype, raw), (200, "image/jpeg", b"\xff\xd8jpeg"))

    def test_events_since(self):
        self.bridge.put("pygmy/a1/event", json.dumps({"event_type": "finished", "title": "T1", "message": "M1"}))
        first = self.bridge.seq
        self.bridge.put("pygmy/a1/event", json.dumps({"event_type": "failed", "title": "T2", "message": "M2"}))
        _, data = self.js(f"/ha/events?since={first}")
        self.assertEqual(data["seq"], self.bridge.seq)
        self.assertEqual(data["events"], [{"seq": self.bridge.seq, "alias": "a1", "event_type": "failed",
                                           "title": "T2", "message": "M2"}])
        self.assertEqual(len(self.js("/ha/events")[1]["events"]), 2)

    def test_command_ok_and_error(self):
        self.assertEqual(self.js("/ha/command", body={"topic": "pygmy/a1/cmd/pause", "payload": "PRESS"}),
                         (200, {"ok": True}))
        self.assertEqual(self.actions, [("a1", "pause", None)])
        code, data = self.js("/ha/command", body={"topic": "pygmy/a1/cmd/nope", "payload": "x"})
        self.assertEqual(code, 400)
        self.assertIn("unknown command topic", data["error"])
        code, data = self.js("/ha/command", body={"topic": "pygmy/a1/cmd/stop", "payload": "PRESS"})
        self.assertEqual((code, data), (400, {"error": "printer is idle"}))

    def test_needs_bearer(self):
        for path in ("/ha/snapshot", "/ha/events", "/ha/photo/a1"):
            self.assertEqual(self.call(path, token=None)[0], 401)
            self.assertEqual(self.call(path, token="x" * 40)[0], 401)
        self.assertEqual(self.call("/ha/command", token=None, body={"topic": "t", "payload": "p"})[0], 401)

    def test_snapshot_refused_in_mqtt_mode(self):
        with mock.patch.object(server, "ha_mode", return_value="mqtt"):
            self.assertEqual(self.js("/ha/snapshot"), (503, {"error": "Home Assistant is set to MQTT in Pygmy settings"}))

    def test_snapshot_refused_when_off(self):
        with mock.patch.object(server, "ha_mode", return_value="off"):
            self.assertEqual(self.js("/ha/snapshot"), (503, {"error": "Home Assistant is off in Pygmy settings"}))

    def test_command_refused_in_mqtt_mode(self):
        with mock.patch.object(server, "ha_mode", return_value="mqtt"):
            code, data = self.js("/ha/command", body={"topic": "pygmy/a1/cmd/pause", "payload": "PRESS"})
        self.assertEqual((code, data), (503, {"error": "Home Assistant is set to MQTT in Pygmy settings"}))
        self.assertEqual(self.actions, [])

    def test_snapshot_carries_instance(self):
        with mock.patch.object(server, "ha_mode", return_value="integration"):
            self.assertEqual(self.js("/ha/snapshot")[1]["instance"], server.instance_id())

    def test_photo_unknown_printer_404(self):
        self.assertEqual(self.js("/ha/photo/zz"), (404, {"error": "no printer zz"}))

    def test_401_says_why_and_503_before_startup(self):
        self.assertEqual(self.js("/ha/snapshot", token=None),
                         (401, {"error": "missing or wrong key: pair this device again"}))
        server.HA = None
        for path in ("/ha/snapshot", "/ha/events", "/ha/photo/a1"):
            self.assertEqual(self.js(path), (503, {"error": "Pygmy is still starting"}))
        self.assertEqual(self.js("/ha/command", body={"topic": "t", "payload": "p"})[0], 503)

    def test_live_failure_skips_that_printer(self):
        with mock.patch.object(server, "tool_camera_urls", side_effect=KeyError("boom")):
            code, data = self.js("/ha/snapshot")
        self.assertEqual((code, data["live"]), (200, {}))

    def test_epoch_in_snapshot_and_events_and_new_per_bridge(self):
        epoch = self.js("/ha/snapshot")[1]["epoch"]
        self.assertTrue(epoch)
        self.assertEqual(self.js("/ha/events")[1]["epoch"], epoch)
        other = ha_mqtt.HaBridge(None, None, None, None, ["a1"], lambda a: {}, None)
        self.assertNotEqual(other.epoch, epoch)

    def test_live_has_rtsp_url(self):
        env = {"PYGMY_RTSP_USER": "u", "PYGMY_RTSP_PASS": "p", "PYGMY_PUBLIC_HOST": "pygmy.lan"}
        with mock.patch.dict("os.environ", env):
            _, data = self.js("/ha/snapshot")
        self.assertEqual(data["live"], {"a1": {"stream_source": "rtsp://u:p@pygmy.lan:8554/a1", "name": "a1"}})


if __name__ == "__main__":
    unittest.main()
