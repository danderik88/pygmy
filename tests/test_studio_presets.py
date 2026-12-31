"""Bambu Studio presets: the names of the user's own filament presets, found by the id the printer reports."""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from testkit import installed, make_app, server  # noqa: E402
from tools import filament  # noqa: E402

PRESET = {"filament_id": "P3a454c4", "name": "My ABS @Bambu Lab H2D 0.4 nozzle", "from": "User", "inherits": "Bambu ABS @base",
          "filament_type": ["ABS"], "filament_vendor": ["Generic"],
          "nozzle_temperature_range_low": ["240"], "nozzle_temperature_range_high": ["270"]}


class StudioPresets(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"STATE_DIRECTORY": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.enterContext(installed(make_app()))

    def test_added_presets_name_the_slots(self):
        got = json.loads(server.tool_studio_presets({"files": [json.dumps(PRESET), "{}", "not json"]})[-1]["text"])
        self.assertEqual(got, {"added": 1, "total": 1, "skipped": 2})
        entry = server.studio_entries()[0]
        self.assertEqual((entry["name"], entry["type"], entry["min"], entry["max"]), ("My ABS", "ABS", 240, 270))
        slots = [{"slot": "HT1", "name": None, "profile_id": "P3a454c4"}, {"slot": "A1", "name": "PLA Basic", "profile_id": "GFA00"}]
        with mock.patch.object(filament, "user_spool_entries", lambda alias: []):
            server.name_slots("h2d", slots)
        self.assertEqual([s["name"] for s in slots], ["My ABS", "PLA Basic"])

    def test_files_that_are_not_presets_say_why(self):
        with self.assertRaises(server.ToolError) as caught:
            server.tool_studio_presets({"files": ['{"name": "x"}']})
        self.assertIn("filament_id", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
