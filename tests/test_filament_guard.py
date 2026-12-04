"""Task 4: load only onto an empty nozzle, unload only a loaded one, say it needs someone, show the step."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))
from pygmy import server  # noqa: E402
import test_pygmy_direct as direct_tests  # noqa: E402

EMPTY = {"print": {"hw_switch_state": 0, "ams": {"tray_now": "255"}}}
LOADED = {"print": {"hw_switch_state": 1, "ams": {"tray_now": "254"}}}
UNIT = {"id": "0", "tray": [{"id": "0"}]}


class ExternalLoaded(unittest.TestCase):
    def test_no_ams(self):
        f = server.external_loaded
        self.assertTrue(f({"tray_now": 254, "filament_sensor": True, "ams": []}))
        self.assertTrue(f({"tray_now": 254, "filament_sensor": False, "ams": []}))
        self.assertTrue(f({"tray_now": 0, "filament_sensor": True, "ams": []}))
        self.assertFalse(f({"tray_now": 255, "filament_sensor": False, "ams": []}))
        self.assertIsNone(f({"tray_now": 255, "filament_sensor": True, "ams": []}))
        self.assertIsNone(f({"tray_now": None}))

    def test_ams_looks_at_the_external_spool_only(self):
        f = server.external_loaded
        self.assertTrue(f({"tray_now": 254, "filament_sensor": False, "ams": [UNIT]}))
        self.assertFalse(f({"tray_now": 255, "filament_sensor": True, "ams": [UNIT]}))
        self.assertIsNone(f({"tray_now": 2, "filament_sensor": True, "ams": [UNIT]}))
        self.assertIsNone(f({"tray_now": 2, "filament_sensor": False, "ams": [UNIT]}))

    def test_klipper_has_no_such_fields(self):
        self.assertIsNone(server.external_loaded({"state": "IDLE"}))
        self.assertIsNone(server.filament_change({"state": "IDLE"}))


class FilamentChange(unittest.TestCase):
    def test_none_unless_changing(self):
        self.assertIsNone(server.filament_change({"ams_status": 0, "tray_now": 254}))
        self.assertIsNone(server.filament_change({"ams_status": 0x0304}))

    def test_external_spool_steps(self):
        raw = {"ams_status": 0x0102, "tray_now": 254, "ams": [], "stage": 24,
               "temperatures": {"nozzle": 148, "nozzle_target": 250}}
        self.assertEqual(server.filament_change(raw),
                         {"kind": "load", "step": "Heat the nozzle", "nozzle": 148, "target": 250})
        raw["ams_status"] = 0x0105
        self.assertEqual(server.filament_change(raw)["step"], "Push new filament into extruder")
        raw["ams_status"] = 0x0107
        self.assertEqual(server.filament_change(raw)["step"], "Purge old filament")
        raw["ams_status"] = 0x0199
        self.assertEqual(server.filament_change(raw)["step"], "Working")

    def test_no_ams_cut_and_pull_back_steps(self):
        raw = {"ams_status": 0x0104, "tray_now": 255, "ams": []}
        self.assertEqual(server.filament_change(raw)["step"], "Pull back current filament")
        raw["ams_status"] = 0x0103
        self.assertEqual(server.filament_change(raw)["step"], "Cut filament")

    def test_ams_column_and_unload(self):
        raw = {"ams_status": 0x0103, "tray_now": 1, "ams": [UNIT], "stage": 22, "temperatures": {}}
        c = server.filament_change(raw)
        self.assertEqual((c["kind"], c["step"]), ("unload", "Cut filament"))
        raw["ams_status"] = 0x0106
        self.assertEqual(server.filament_change(raw)["step"], "Push new filament into extruder")


class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "a1.json").write_text(json.dumps(direct_tests.PROFILE))
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True, profiles=str(tmp), public_url="http://pygmy")
        server.open_db(str(tmp / "state.db"))
        self.link = server.LINKS["a1"] = direct_tests.FakeLink(state="IDLE")

    def tearDown(self):
        server.DB.close()
        server.LINKS.clear()
        server.CFG.pop("control", None)
        self.tmp.cleanup()

    def test_load_refused_when_loaded(self):
        self.link.feed(LOADED)
        with self.assertRaises(server.ToolError) as e:
            server.tool_prepare_load_filament({"printer": "a1"})
        self.assertIn("filamento già caricato: prima scaricalo", str(e.exception))

    def test_unload_refused_when_empty(self):
        self.link.feed(EMPTY)
        with self.assertRaises(server.ToolError) as e:
            server.tool_prepare_unload_filament({"printer": "a1"})
        self.assertIn("nessun filamento caricato", str(e.exception))

    def test_allowed_cases_say_at_the_printer(self):
        self.link.feed(EMPTY)
        text = json.loads(server.tool_prepare_load_filament({"printer": "a1"})[0]["text"])
        self.assertTrue(text["summary"].startswith("Da fare davanti alla stampante: "))
        self.link.feed(LOADED)
        text = json.loads(server.tool_prepare_unload_filament({"printer": "a1"})[0]["text"])
        self.assertTrue(text["summary"].startswith("Da fare davanti alla stampante: "))

    def test_ams_slot_active_means_no_guard(self):
        self.link.feed({"print": {"hw_switch_state": 1, "ams": {"tray_now": "1", "ams": [UNIT]}}})
        text = json.loads(server.tool_prepare_load_filament({"printer": "a1"})[0]["text"])
        self.assertIn("confirm_token", text)

    def test_status_carries_filament_change(self):
        self.link.feed({"print": {"ams_status": 258, "stg_cur": 24, "nozzle_temper": 148, "nozzle_target_temper": 250,
                                  "ams": {"tray_now": "254"}}})
        s = server.status_dict({"printer": "a1"})
        self.assertEqual(s["filament_change"]["step"], "Heat the nozzle")
        self.link.feed({"print": {"ams_status": 0}})
        self.assertIsNone(server.status_dict({"printer": "a1"})["filament_change"])


if __name__ == "__main__":
    unittest.main()
