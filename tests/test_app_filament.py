"""Task 4: the Filament tab only offers Load/Unload when they make sense, and shows the printer's step."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


def _state(status):
    m = re.search(r"\nfunction filamentState\(s\) \{.*?\n\}\n", PAGE, re.S)
    assert m, "filamentState missing"
    code = m.group(0) + f"\nconsole.log(JSON.stringify(filamentState({json.dumps(status)})));\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "f.js"
        path.write_text(code)
        run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


class Text(unittest.TestCase):
    def test_confirm_text_and_refusals(self):
        self.assertIn("Do this at the printer: you will push the filament and watch the nozzle.", PAGE)
        self.assertIn("Do this at the printer: you will pull the filament and watch the nozzle.", PAGE)
        self.assertIn("Filament is already loaded: unload it first", PAGE)
        self.assertIn("No filament is loaded", PAGE)
        self.assertIn('id="fwhy"', PAGE)
        self.assertIn('id="fprogp"', PAGE)


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class State(unittest.TestCase):
    def test_loaded_blocks_load(self):
        f = _state({"tray_now": 254, "filament_sensor": True})
        self.assertEqual((f["loadOk"], f["unloadOk"]), (False, True))
        self.assertIn("unload it first", f["why"])

    def test_empty_blocks_unload(self):
        f = _state({"tray_now": 255, "filament_sensor": False})
        self.assertEqual((f["loadOk"], f["unloadOk"]), (True, False))
        self.assertEqual(f["why"], "No filament is loaded.")

    def test_unknown_and_klipper_allow_both(self):
        for s in ({}, {"tray_now": 2, "ams_units": [{}]}):
            f = _state(s)
            self.assertEqual((f["loadOk"], f["unloadOk"], f["why"]), (True, True, ""))

    def test_progress_line(self):
        f = _state({"tray_now": 254, "filament_change": {"kind": "load", "step": "Heat the nozzle", "nozzle": 248.2, "target": 250}})
        self.assertEqual(f["progress"], "Loading filament · Heat the nozzle · 248/250 °C")
        self.assertEqual((f["loadOk"], f["unloadOk"]), (False, False))


if __name__ == "__main__":
    unittest.main()
