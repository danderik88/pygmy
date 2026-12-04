"""Task 5: the Filament tab has the printer picker and shows the printer's own external spool."""
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


def _show(sp, ext):
    m = re.search(r"\nfunction extSpoolShow\(sp, ext\) \{.*?\n\}\n", PAGE, re.S)
    assert m, "extSpoolShow missing"
    code = m.group(0) + f"\nconsole.log(JSON.stringify(extSpoolShow({json.dumps(sp)}, {json.dumps(ext)})));\n"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "f.js"
        path.write_text(code)
        run = subprocess.run([shutil.which("node"), str(path)], capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


class Picker(unittest.TestCase):
    def test_header_is_outside_main_so_every_tab_can_show_it(self):
        main = PAGE.index("<main>")
        self.assertLess(PAGE.index('<div class="head"'), main)
        self.assertLess(PAGE.index('id="pick"'), main)
        self.assertEqual(PAGE.count('id="pick"'), 1)

    def test_one_handler_and_filament_reloads_on_switch(self):
        self.assertEqual(PAGE.count('$("pick").onclick'), 1)
        sel = re.search(r"function selectPrinter\(a\) \{.*?\n\}\n", PAGE, re.S).group(0)
        self.assertIn("loadFil()", sel)

    def test_header_sheets_are_outside_main(self):
        end = PAGE.index("</main>")
        for sid in ("printers", "sets"):
            self.assertGreater(PAGE.index(f'id="{sid}"'), end, sid)

    def test_switch_drops_old_state_and_loadfil_checks_printer(self):
        sel = re.search(r"function selectPrinter\(a\) \{.*?\n\}\n", PAGE, re.S).group(0)
        for need in ("editSlot = null", "amsSel = 0", "spoolHold = null", "slotHold = null"):
            self.assertIn(need, sel)
        fil = re.search(r"async function loadFil\(\) \{.*?\n\}\n", PAGE, re.S).group(0)
        self.assertIn("who !== PRINTER", fil)
        self.assertIn("let st = null", fil)

    def test_printer_material_says_why(self):
        self.assertEqual(PAGE.count("(from printer): choose its profile"), 2)

    def test_print_now_hides_the_header(self):
        self.assertIn('$("hdr").hidden', PAGE)


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class Spool(unittest.TestCase):
    def test_nothing_loaded_shows_the_printers_spool(self):
        f = _show({}, {"state": "PETG", "color": "#FF0000"})
        self.assertEqual((f["material"], f["color"]), ("PETG", "FF0000FF"))

    def test_saved_spool_wins(self):
        f = _show({"material": "PLA", "color": "00AE42FF", "profile_id": "x"}, {"state": "PETG", "color": "#FF0000"})
        self.assertEqual((f["material"], f["color"]), ("PLA", "00AE42FF"))

    def test_empty_and_missing(self):
        for ext in ({"state": "empty"}, {}, None):
            f = _show({}, ext)
            self.assertEqual((f["material"], f["color"]), ("", ""))

    def test_material_without_colour(self):
        f = _show({}, {"state": "ABS"})
        self.assertEqual((f["material"], f["color"]), ("ABS", ""))


if __name__ == "__main__":
    unittest.main()
