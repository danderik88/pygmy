"""A warning shown as a bare code gets its human text. Run: python3 -m unittest discover -s tests"""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import server  # noqa: E402
from printer_link import PrinterLink  # noqa: E402

DATA = ROOT / "tests" / "data"


def errors(**fields):
    link = PrinterLink("a1", "host", "03919A000000000", "code", "/nonexistent")
    for line in (DATA / "a1_idle.jsonl").read_text().splitlines():
        link.feed(json.loads(line))
    link.feed({"print": fields})
    return link.snapshot()["hms_errors"]


class ErrorText(unittest.TestCase):
    def test_known_print_error_says_what_it_is(self):
        e = errors(print_error=0x05008062)[0]
        self.assertIn("Build plate marker", e["description"])
        self.assertIn("0x05008062", e["description"])
        self.assertIn("Build plate marker", server.attention({"hms_errors": [e]})[0]["description"])

    def test_unknown_print_error_keeps_the_code(self):
        self.assertEqual(errors(print_error=0x0500FFFF)[0]["description"],
                         "Unknown printer error (print_error 0x0500FFFF): see the printer screen for what it asks")

    def test_known_hms_says_what_it_is(self):
        e = errors(hms=[{"attr": 0x0C000300, "code": 0x0002000C}])[0]
        self.assertIn("Build plate marker", e["description"])
        self.assertIn("HMS 0C00-0300-0002-000C", e["description"])


if __name__ == "__main__":
    unittest.main()
