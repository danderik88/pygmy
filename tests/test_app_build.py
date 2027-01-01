import pathlib
import shutil
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_app  # noqa: E402


class AppBuildTest(unittest.TestCase):
    def test_app_html_is_built_from_parts(self):
        current = (ROOT / "src/pygmy/app.html").read_bytes().decode("utf-8")
        self.assertEqual(current, build_app.build(), "app.html is stale: run python3 tools/build_app.py")

    def test_every_listed_part_exists(self):
        for p in build_app.PARTS:
            self.assertTrue((build_app.PARTS_DIR / p).is_file(), p)

    def test_no_unlisted_part(self):
        found = {f.relative_to(build_app.PARTS_DIR).as_posix()
                 for f in build_app.PARTS_DIR.rglob("*") if f.is_file()}
        self.assertEqual(found, set(build_app.PARTS))




class PrintNowPowerOffWiredTest(unittest.TestCase):
    def test_printer_off_message_and_power_on_button(self):
        html = (pathlib.Path(__file__).resolve().parent.parent / "src/pygmy/app.html").read_text()
        for needle in ('id="pnpoweron"', "Printer off. Turn it on to print", 'info.power === "off" ? " — Off"'):
            self.assertIn(needle, html)


@unittest.skipUnless(shutil.which("node"), "node not on PATH")
class EntitySearchTest(unittest.TestCase):
    def test_every_word_matches_name_or_id(self):
        src = (pathlib.Path(__file__).resolve().parent.parent / "src/pygmy/app/js/13-accessories.js").read_text()
        match = next(l for l in src.splitlines() if l.startswith("const accMatch"))
        code = match + """
const hay = "Luce Garage switch.shelly_1";
console.log(JSON.stringify(["", "garage", "SHELLY luce", " luce  ", "cucina", "luce cucina"].map(q => accMatch(hay, q))));"""
        run = subprocess.run([shutil.which("node"), "-e", code], capture_output=True, text=True)
        self.assertEqual(run.stdout.strip(), "[true,true,true,true,false,false]", run.stderr)


if __name__ == "__main__":
    unittest.main()
