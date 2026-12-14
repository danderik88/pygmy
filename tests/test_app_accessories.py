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
