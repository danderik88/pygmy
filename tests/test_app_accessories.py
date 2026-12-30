"""Accessories in the app: Options and Settings sections, Device Control cards, wired tools."""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

PAGE = (Path(__file__).resolve().parents[1] / "src" / "pygmy" / "app.html").read_text()


class AppAccessories(unittest.TestCase):
    def test_sections_present(self):
        for text in ('sec("acc", "Accessories"', 'sec("room", "Room"', "+ Add", "Heat to", "Chamber heater"):
            self.assertIn(text, PAGE)

    def test_tools_wired(self):
        for tool in ("accessory_entities", "accessory_add", "accessory_rename", "accessory_remove", "accessory_command"):
            self.assertRegex(PAGE, rf'rpc\("{tool}"')

    def test_dryer_strings(self):
        self.assertIn('dryer: "Filament dryer"', PAGE)
        room = re.search(r"const ACC_KINDS_ROOM = (\[.*?\]);", PAGE).group(1)
        self.assertNotIn("dryer", room)
        self.assertRegex(PAGE, r"last\s*&&\s*last\.dry_presets")
        self.assertRegex(PAGE, r'data-acc="link"[^`]*>Feeds<')
        # drying temperatures come from the server, never from the page
        self.assertNotRegex(PAGE, r"PETG 65|\"PLA\", 50|ASA/ABS")

    def test_dryer_tools_wired(self):
        self.assertRegex(PAGE, r'rpc\("accessory_link", \{ id, ams \}')
        self.assertRegex(PAGE, r'rpc\("accessory_add", args')
        self.assertRegex(PAGE, r'accSend\(c\.id, "dry", value')
        self.assertRegex(PAGE, r'accSend\(a\.id, "off", a\.per_bay \? \{ bay \} : undefined')
        self.assertRegex(PAGE, r'\.\.\.\(c\.bay != null \? \{ bay: c\.bay \}')
        self.assertIn("if (acc.per_bay && !b) return toast(", PAGE)
        self.assertIn("is not reported by Home Assistant right now", PAGE)

    def test_per_bay_buttons_not_gated_on_can_dry(self):
        line = next(l for l in PAGE.splitlines() if "data-bstop" in l)
        self.assertNotIn("can_dry", line)
        self.assertRegex(line, r"sl\.bay\.drying \? `[^`]*data-bstop")
        self.assertRegex(line, r"!sl\.empty \? `[^`]*data-bdry")

    def test_power_ui(self):
        for text in ('power: "Printer power"', 'id="camoff"', "Printer off", "Turn on", "Starting…", "Auto power off", "backdrop-filter: blur", "set_auto_off"):
            self.assertIn(text, PAGE)
        room = re.search(r"const ACC_KINDS_ROOM = (\[.*?\]);", PAGE).group(1)
        self.assertNotIn("power", room)
        self.assertRegex(PAGE, r'confirm\(`Turn off \$\{nameOf\(PRINTER\)\}\?`\)[^\n]*\n?[^\n]*accSend\(a\.id, "off"')

    def test_power_overlay_robust(self):
        self.assertIn("Printer didn't come online", PAGE)
        self.assertRegex(PAGE, r"setTimeout\([^\n]*powerStarting[^\n]*\n?[^\n]*\}, 90000\)")
        self.assertRegex(PAGE, r'rpc\("accessory_command", \{ id, action: "on" \}')
        self.assertRegex(PAGE, r'\$\("camoff"\)\.onclick = e => \{ e\.stopPropagation\(\)')
        self.assertIn("powerSawDown", PAGE)

    def test_no_bambu(self):
        self.assertNotIn("Bambu", PAGE.replace("Bambu Studio", ""))

    def test_script_parses(self):
        import shutil
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        scripts = re.findall(r"<script>(.*?)</script>", PAGE, re.S)
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "app.js"
            f.write_text("\n".join(scripts))
            r = subprocess.run([node, "--check", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
