"""Home Assistant: Pygmy's own lists (queue, ready-to-print files, print requests) as read-only sensors."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
import sqlite3
from unittest import mock
sys.path.insert(0, str(ROOT / "tests"))
from testkit import installed, make_app, server  # noqa: E402
from pygmy.ha import discovery as ha_discovery  # noqa: E402
from pygmy.ha import state as ha_state  # noqa: E402

STATUS = {"queue_files": ["a.gcode.3mf", "b.gcode.3mf"], "ready_files": ["c.gcode.3mf"], "requests_pending": 1}


def find(pairs, alias, obj):
    return next((c for t, c in pairs.items() if t.endswith(f"/pygmy_{alias}/{obj}/config")), None)


class Extras(unittest.TestCase):
    def test_flat_state_counts(self):
        flat = ha_state.flat_state(STATUS)
        self.assertEqual((flat["queue_count"], flat["ready_count"], flat["requests_pending"]), (2, 1, 1))
        self.assertEqual(flat["queue_items"], ["a.gcode.3mf", "b.gcode.3mf"])
        self.assertEqual(flat["ready_items"], ["c.gcode.3mf"])

    def test_flat_state_empty(self):
        flat = ha_state.flat_state({})
        self.assertEqual((flat["queue_count"], flat["ready_count"], flat["requests_pending"]), (0, 0, 0))
        self.assertEqual((flat["queue_items"], flat["ready_items"]), ([], []))

    def test_discovery_has_extras(self):
        pairs = dict(ha_discovery.discovery("a1"))
        for obj, name, tpl in (("queue", "Queue", "queue_count"), ("ready_files", "Ready to print", "ready_count"),
                               ("print_requests", "Print requests", "requests_pending")):
            cfg = find(pairs, "a1", obj)
            self.assertIsNotNone(cfg, obj)
            self.assertEqual(cfg["name"], name)
            self.assertEqual(cfg["value_template"], "{{ value_json.%s }}" % tpl)
            self.assertNotIn("command_topic", cfg)
        self.assertIn("queue_items", find(pairs, "a1", "queue")["json_attributes_template"])
        self.assertIn("ready_items", find(pairs, "a1", "ready_files")["json_attributes_template"])
        self.assertTrue(find(pairs, "a1", "queue")["json_attributes_topic"].endswith("/state"))

    def test_lists_capped_at_20(self):
        flat = ha_state.flat_state({"queue_files": [f"f{i}" for i in range(25)], "ready_files": [f"r{i}" for i in range(30)]})
        self.assertEqual((flat["queue_count"], flat["ready_count"]), (25, 30))
        self.assertEqual((len(flat["queue_items"]), len(flat["ready_items"])), (20, 20))

    def test_server_lists_from_db(self):
        db = sqlite3.connect(":memory:")
        db.executescript("CREATE TABLE uploads (file_id INTEGER PRIMARY KEY, name TEXT);"
                         "CREATE TABLE queue (id INTEGER PRIMARY KEY, printer TEXT, file_id INTEGER);"
                         "CREATE TABLE print_requests (id INTEGER PRIMARY KEY, printer TEXT, status TEXT);"
                         "INSERT INTO uploads VALUES (1,'a'),(2,'b'),(3,'gone');"
                         "INSERT INTO queue (printer, file_id) VALUES ('a1',1),('a1',2),('p1s',1),('a1',3);"
                         "INSERT INTO print_requests (printer, status) VALUES ('a1','pending'),('a1','done'),('p1s','pending');")
        with installed(make_app(db=db)), mock.patch.object(server.library, "exists", lambda f: f != 3):
            out = server.pygmy_lists("a1")
        self.assertEqual(out, {"queue_files": ["a", "b"], "ready_files": ["b", "a"], "requests_pending": 1})

    def test_fixture_tool_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fixture.json"
            out = subprocess.run([sys.executable, str(ROOT / "tools" / "ha_fixture.py"), str(path)], capture_output=True,
                                 text=True, cwd=ROOT, timeout=60)
            self.assertEqual(out.returncode, 0, out.stderr)
            data = json.loads(path.read_text())
        self.assertRegex(data["states"]["pygmy/a1/photo"], r"^photo:\d+$")
        self.assertTrue(any("pygmy_ams_" in t for t in data["configs"]))
        self.assertTrue(data["configs"])
        self.assertTrue(data["states"])
        self.assertEqual({e["event_type"] for e in data["events"]}, {"finished", "spaghetti"})
        self.assertTrue(all(v["stream_source"].startswith("rtsp://") for v in data["live"].values()))


if __name__ == "__main__":
    unittest.main()
