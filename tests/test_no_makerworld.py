"""Pygmy has no MakerWorld of any kind (project rule)."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "pygmy"))
import server  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

class NoMakerWorld(unittest.TestCase):
    def test_makerworld_link_refused(self):
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True, orca_wake_url="")
        with self.assertRaises(server.ToolError) as cm:
            server.tool_request_print({"printer": "a1", "url": "https://makerworld.com/en/models/1-cube"})
        self.assertIn("printables.com", str(cm.exception))
        self.assertNotIn("makerworld", str(cm.exception).lower())

    def test_no_mw_tools(self):
        self.assertFalse([n for n in {**server.TOOLS, **server.APP_TOOLS} if n.startswith("mw_")])

    def test_no_makerworld_anywhere(self):
        hits = subprocess.run(["git", "grep", "-il", "makerworld", "--", "src", "tests", "tools", "README.md"],
                              cwd=ROOT, capture_output=True, text=True).stdout.split()
        self.assertEqual([h for h in hits if h != "tests/test_no_makerworld.py"], [])


if __name__ == "__main__":
    unittest.main()
