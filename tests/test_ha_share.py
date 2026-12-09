"""Per-printer Home Assistant sharing: the switch, the bridge filter, the snapshot, the refusal, the app."""
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import ha_mqtt, server  # noqa: E402

PAGE = (ROOT / "src" / "pygmy" / "app.html").read_text()
SERIAL = "00M09D470300123"
STATUS = {"state": "IDLE", "connected": True, "ams_units": [{
    "unit": "A", "serial": SERIAL, "model": "AMS", "humidity": 3, "humidity_raw": 30, "temp": 25, "dry_time": 0,
    "info": "x", "slots": [{"slot": "A1", "material": "PLA", "empty": False}]}]}


class Fixture(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key))")
        for patch in (mock.patch.object(server, "DB", self.db),
                      mock.patch.dict(server.CFG, {"printers": {"a1": 1, "p1s": 2}})):
            patch.start()
            self.addCleanup(patch.stop)
        self.bridge = ha_mqtt.HaBridge(None, 1883, None, None, ["a1", "p1s"], lambda a: STATUS if a == "a1" else {"state": "IDLE", "connected": True}, mock.Mock(),
                                       names={"a1": "Alpha", "p1s": "Bravo"}, shared=server.ha_shared)
        patch = mock.patch.object(server, "HA", self.bridge)
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(server, "tool_camera_urls", lambda args: [{"text": json.dumps({"rtsp": "rtsp://192.0.2.9/" + args["printer"]})}])
        patch.start()
        self.addCleanup(patch.stop)

    def set_share(self, alias, on):
        server.tool_set_ha_share({"printer": alias, "on": on})

    def snap(self):
        return server.ha_snapshot(-1)

    def configs_of(self, snap, alias):
        return {t for t, c in snap["configs"].items() if c and f"pygmy_{alias}" in json.dumps(c)}


class Share(Fixture):
    def test_default_on(self):
        self.assertTrue(server.ha_shared("a1"))
        self.bridge.add_alias("a1", "Alpha")
        self.bridge.publish_states()
        snap = self.snap()
        self.assertTrue(self.configs_of(snap, "a1"))
        self.assertEqual(set(snap["live"]), {"a1", "p1s"})

    def test_off_clears_everything_and_on_restores_the_same_topics(self):
        self.bridge.add_alias("a1", "Alpha")
        self.bridge.add_alias("p1s", "Bravo")
        self.bridge.publish_states()
        before = self.snap()
        a1 = self.configs_of(before, "a1")
        ams = {t for t in before["configs"] if "pygmy_ams_" in t}
        self.assertTrue(a1 and ams)
        self.set_share("a1", False)
        gone = self.snap()
        self.assertEqual(self.configs_of(gone, "a1"), set())
        self.assertNotIn("pygmy/a1/state", gone["states"])
        self.assertTrue(self.configs_of(gone, "p1s"))  # the other printer stays
        self.assertFalse({t for t in gone["configs"] if "pygmy_ams_" in t})
        delta = server.ha_snapshot(before["seq"])
        self.assertTrue(all(delta["configs"].get(t, "x") is None for t in a1 | ams))
        self.bridge.publish_states()  # an unshared printer stays out
        self.assertEqual(self.configs_of(self.snap(), "a1"), set())
        self.assertNotIn("pygmy/a1/state", self.snap()["states"])
        self.set_share("a1", True)
        self.bridge.publish_states()
        after = self.snap()
        self.assertEqual(self.configs_of(after, "a1"), a1)
        self.assertTrue(ams <= set(after["configs"]))
        self.assertIn("pygmy/a1/state", after["states"])

    def test_live_skips_unshared(self):
        self.set_share("a1", False)
        self.assertEqual(set(self.snap()["live"]), {"p1s"})

    def test_set_needs_a_boolean(self):
        with self.assertRaises(server.ToolError):
            server.tool_set_ha_share({"printer": "a1", "on": "no"})
        with self.assertRaises(server.ToolError):
            server.tool_set_ha_share({"printer": "zz", "on": True})

    def test_info_carries_the_setting(self):
        self.assertIs(server.ha_shared("a1"), True)
        self.set_share("a1", False)
        self.assertIs(server.ha_shared("a1"), False)
        self.assertIs(server.ha_shared("p1s"), True)

    def test_refusal_names_the_printer_in_english(self):
        self.set_share("a1", False)
        with self.assertRaises(server.ToolError) as ctx:
            server.ha_action("a1", "pause", None, "k")
        self.assertEqual(str(ctx.exception), "Alpha is not shared with Home Assistant (Pygmy, printer Options)")
        with mock.patch.object(server, "require_support"), mock.patch.object(server, "execute", return_value=[]), \
                mock.patch.object(server, "command_reply", return_value=None):
            server.ha_action("p1s", "pause", None, "k")  # the shared one still works

    def test_bridge_command_refused_with_the_reason(self):
        self.bridge.run_action = server.ha_action
        self.set_share("a1", False)
        why = self.bridge.handle("pygmy/a1/cmd/pause", "PRESS")
        self.assertIn("Alpha is not shared with Home Assistant", why)


class Races(Fixture):
    def live_configs(self, alias):
        snap = self.snap()
        mine = self.configs_of(snap, alias)
        return mine | {t for t, c in snap["configs"].items() if c and f"pygmy_{alias}" in json.dumps(c)}

    def test_switch_off_during_read_status_leaves_nothing(self):
        self.bridge.add_alias("a1", "Alpha")
        self.bridge.publish_states()
        self.assertTrue(self.live_configs("a1"))

        def reads(alias):
            if alias == "a1":
                self.set_share("a1", False)  # lands while the pass is inside read_status
            return STATUS if alias == "a1" else {"state": "IDLE", "connected": True}
        self.bridge.read_status = reads
        self.bridge.publish_states()
        snap = self.snap()
        self.assertEqual(self.live_configs("a1"), set())
        self.assertFalse([t for t in snap["configs"] if "pygmy_ams_" in t])
        self.assertNotIn("pygmy/a1/state", snap["states"])
        self.assertNotIn(SERIAL.lower(), self.bridge.ams_location)
        self.assertEqual(set(snap["live"]), {"p1s"})

    def test_ams_map_survives_restart_and_is_cleared_on_connect(self):
        saved = {}
        store = (lambda: dict(saved), lambda known: saved.update(known) or None)
        first = ha_mqtt.HaBridge(None, 1883, None, None, ["a1"], lambda a: STATUS, mock.Mock(),
                                 names={"a1": "Alpha"}, shared=lambda a: True, ams_store=store)
        first.add_alias("a1", "Alpha")
        first.publish_states()
        self.assertEqual(saved[SERIAL.lower()]["alias"], "a1")
        # restart: unshared while MQTT was down
        second = ha_mqtt.HaBridge("h", 1883, None, None, ["a1"], lambda a: STATUS, mock.Mock(),
                                  names={"a1": "Alpha"}, shared=lambda a: False, ams_store=store)
        client = mock.Mock()
        second.client = client
        reason = mock.Mock(is_failure=False)
        second._on_connect(client, None, None, reason, None)
        sent = {c.args[0]: c.args[1] for c in client.publish.call_args_list}
        ams = [t for t in sent if f"pygmy_ams_{SERIAL.lower()}/" in t and t.endswith("/config")]
        self.assertTrue(ams)
        self.assertTrue(all(sent[t] == "" for t in ams))

    def test_ams_command_for_unshared_printer_is_refused_with_the_reason(self):
        self.bridge.add_alias("a1", "Alpha")
        self.bridge.publish_states()
        self.set_share("a1", False)
        self.assertIn(SERIAL.lower(), self.bridge.ams_known)
        why = self.bridge.handle(f"pygmy/ams/{SERIAL.lower()}/cmd/dry_start", "PRESS")
        self.assertEqual(why, "Alpha is not shared with Home Assistant (Pygmy, printer Options)")


class AppPage(unittest.TestCase):
    def test_switch_and_note(self):
        for s in ("Share with Home Assistant", "Off: this printer, its AMS and its cameras leave Home Assistant, and Home Assistant cannot control it.",
                  '"set_ha_share"', "__ha_share"):
            self.assertIn(s, PAGE)
        self.assertIn('sec("hashare", "Home Assistant"', PAGE[PAGE.index("$(\"optrows\").innerHTML"):PAGE.index("$(\"setrows\").innerHTML")])

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_scripts_parse(self):
        scripts = re.findall(r"<script>(.*?)</script>", PAGE, re.S)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "app.js"
            path.write_text("\n".join(scripts))
            run = subprocess.run([shutil.which("node"), "--check", str(path)], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)


if __name__ == "__main__":
    unittest.main()
