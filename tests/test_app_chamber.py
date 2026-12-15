"""Chamber temperature and heater: shown from what the printer reports, not from a per-model table."""
import json
import re
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pygmy"))

import onboard  # noqa: E402
import printer_link  # noqa: E402
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from pygmy import server  # noqa: E402

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


def _chamber(s):
    fn = re.search(r"\nfunction chamberText\(.*?\n\}\n", PAGE, re.S).group(0)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "ch.js"
        path.write_text(fn + f"\nconsole.log(JSON.stringify(chamberText({json.dumps(s)})));\n")
        run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


class ChamberOnPage(unittest.TestCase):
    def test_bed_tile_has_chamber_line(self):
        tile = PAGE[PAGE.index('id="bedtile"'):]
        tile = tile[:tile.index("</button>")]
        self.assertIn('id="chamb"', tile)
        render = PAGE[PAGE.index('$("bed").textContent'):]
        self.assertIn('chamberText(s)', render[:2000])

    @unittest.skipUnless(shutil.which("node"), "node not on PATH")
    def test_text(self):
        self.assertEqual(_chamber({"chamber_temp": 42}), "Chamber 42 °C")
        self.assertEqual(_chamber({"chamber_temp": 38.6}), "Chamber 39 °C")
        for s in ({}, {"chamber_temp": None}, {"chamber_temp": 0}):  # no sensor: nothing shown
            self.assertEqual(_chamber(s), "")
        self.assertEqual(_chamber({"chamber_temp": 41.6, "chamber_heater": {"target": 60}}), "Chamber 42 °C / 60 °C")
        self.assertEqual(_chamber({"chamber_temp": 30, "chamber_heater": {"target": 0}}), "Chamber 30 °C")

    def test_chamber_heater_controls_in_the_bed_sheet(self):
        sheet = PAGE[PAGE.index('id="dev"'):]
        sheet = sheet[:sheet.index("</div></div>")]
        for el in ('id="dch"', 'id="dchtemp"', 'id="dchset"', 'id="dchoff"'):
            self.assertIn(el, sheet)
        js = PAGE[PAGE.index("function setChamber("):]
        js = js[:js.index("\n}\n")]
        self.assertIn('heater: "chamber"', js)
        self.assertIn("prepare_temperature", js)  # heating always asks first
        self.assertIn("confirm_temperature", js)

    def test_script_parses(self):
        script = re.findall(r"<script>(.*?)</script>", PAGE, re.S)[-1]
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(script)
        run = subprocess.run(["node", "--check", f.name], capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stderr)


class ChamberModels(unittest.TestCase):
    def test_sensor_models(self):
        for code in ("N7", "BL-P001", "BL-P002", "C13", "O1D"):  # P2S, X1C, X1, X1E, H2D
            self.assertTrue(onboard.chamber_sensor(code), code)
        for code in ("N2S", "N1", "C11", "C12"):  # A1, A1 mini, P1P, P1S echo a constant 5
            self.assertIs(onboard.chamber_sensor(code), False, code)
        self.assertIsNone(onboard.chamber_sensor("H2S-new"))  # not in the table: decided from the reports

    def test_snapshot_reads_both_layouts(self):
        flat = printer_link.to_snapshot({"gcode_state": "IDLE", "chamber_temper": 31})
        self.assertEqual(flat["chamber_temp"], 31)
        packed = printer_link.to_snapshot({"gcode_state": "IDLE", "device": {"ctc": {"info": {"temp": 45 << 16 | 33}}}})
        self.assertEqual(packed["chamber_temp"], 33)


class ChamberRule(unittest.TestCase):
    """Bambu: shown when the printer reports a real reading; known sensorless models never; Klipper: real objects only."""
    def setUp(self):
        server.CHAMBER_SEEN.clear()

    def read(self, value, code, alias="x", klipper=False):
        return server.chamber_reading(alias, {"chamber_temp": value}, code, klipper)

    def test_sensor_models_show_the_reading(self):
        for code in ("N7", "O1D", "BL-P001"):
            self.assertEqual(self.read(31, code), 31)

    def test_known_sensorless_models_never(self):
        for code in ("N2S", "N1", "C11", "C12"):
            self.assertIsNone(self.read(27, code))

    def test_unknown_model_waits_for_a_real_value(self):
        self.assertIsNone(self.read(5, "", "h2s"))  # the constant the sensorless printers echo
        self.assertIsNone(self.read(0, "", "h2s"))
        self.assertEqual(self.read(29, "", "h2s"), 29)
        self.assertEqual(self.read(5, "", "h2s"), 5)  # seen once: a real sensor, kept even at 5
        self.assertIsNone(self.read(5, "", "other"))

    def test_no_reading_no_chamber(self):
        for value in (None, "hot", True):
            self.assertIsNone(self.read(value, "N7"))

    def test_klipper_reading_comes_only_from_chamber_objects(self):
        self.assertEqual(self.read(5, "KLIPPER-GENERIC", klipper=True), 5)


class FakeLink:
    def __init__(self, snap):
        self.snap = snap

    def snapshot(self):
        return dict(self.snap)


class ChamberStatus(unittest.TestCase):
    def setUp(self):
        server.CHAMBER_SEEN.clear()

    def status(self, snap, code=""):
        with mock.patch.object(server, "link_of", lambda alias: FakeLink(snap)), \
                mock.patch.object(server, "model_code", lambda alias: code), \
                mock.patch.object(server, "DB", None), \
                mock.patch.dict(server.CFG, {"printers": {"h2s": 1}, "control": True}):
            return server.status_dict({"printer": "h2s"})

    def test_unknown_bambu_model_with_a_real_reading(self):
        self.assertEqual(self.status({"connected": True, "state": "IDLE", "chamber_temp": 33})["chamber_temp"], 33)

    def test_a1_reading_hidden(self):
        self.assertNotIn("chamber_temp", self.status({"connected": True, "state": "IDLE", "chamber_temp": 5}, "N2S"))

    def test_heater_passes_through(self):
        heater = {"target": 50, "power": 0.4, "min": 0, "max": 70}
        out = self.status({"connected": True, "state": "IDLE", "chamber_temp": 33, "chamber_heater": heater})
        self.assertEqual(out["chamber_heater"], heater)


class ChamberTemperatureCheck(unittest.TestCase):
    def check(self, snap, target):
        with mock.patch.object(server, "link_of", lambda alias: FakeLink(snap)):
            return server.check_temperature("h2s", "chamber", target)

    def test_no_heater_says_why(self):
        with self.assertRaisesRegex(server.ToolError, "no chamber heater"):
            self.check({"chamber_temp": 30}, 50)

    def test_range_comes_from_the_heater(self):
        snap = {"chamber_heater": {"target": 0, "power": 0, "min": 0, "max": 70}}
        with self.assertRaisesRegex(server.ToolError, "0 to 70"):
            self.check(snap, 80)
        self.assertEqual(self.check(snap, 60), 0)  # ceiling 0: heating the chamber always asks first
        self.assertEqual(self.check(snap, 0), 0)  # off
        with self.assertRaisesRegex(server.ToolError, "whole number"):
            self.check(snap, 50.5)

    def test_bambu_never_gets_a_chamber_command(self):
        with self.assertRaises(KeyError):
            printer_link.build_command("temperature", heater="chamber", target=50)


if __name__ == "__main__":
    unittest.main()
