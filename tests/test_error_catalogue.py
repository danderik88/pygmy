"""Bambu's public error catalogue describes codes the hand tables do not; attention says what can answer them."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import server  # noqa: E402
import printer_link  # noqa: E402
from printer_link import PrinterLink  # noqa: E402

DATA = ROOT / "tests" / "data"
CATALOGUE = json.loads((ROOT / "src" / "pygmy" / "data" / "bambu_errors.json").read_text())


def errors(**fields):
    link = PrinterLink("a1", "host", "03919A000000000", "code", "/nonexistent")
    for line in (DATA / "a1_idle.jsonl").read_text().splitlines():
        link.feed(json.loads(line))
    link.feed({"print": fields})
    return link.snapshot()["hms_errors"]


class ErrorCatalogue(unittest.TestCase):
    def test_catalogue_print_error_says_what_it_is(self):
        e = errors(print_error=0x05008036)[0]
        self.assertEqual(e["description"], "Your sliced file is not consistent with the current printer "
                                           "model. Continue? (print_error 0x05008036)")

    def test_hand_table_wins_over_catalogue_for_hms(self):
        e = errors(hms=[{"attr": 0x0C000300, "code": 0x0002000C}])[0]
        self.assertIn("Build plate marker", e["description"])
        self.assertIn("HMS 0C00-0300-0002-000C", e["description"])

    def test_catalogue_hms_key(self):
        key = next(k for k in CATALOGUE["hms"] if int(k[8:], 16) >= printer_link.FIRST_REAL_ERROR)
        attr, code = int(key[:8], 16), int(key[8:], 16)
        e = errors(hms=[{"attr": attr, "code": code}])[0]
        self.assertIn(CATALOGUE["hms"][key], e["description"])
        self.assertIn(f"(HMS {printer_link.hms_text(attr, code)})", e["description"])

    def test_missing_catalogue_does_not_raise(self):
        with mock.patch.object(printer_link, "CATALOGUE_PATH", Path("/nonexistent/bambu_errors.json")):
            e = errors(print_error=0x05008036)[0]
        self.assertEqual(e["description"], "Unknown printer error (print_error 0x05008036): "
                                           "see the printer screen for what it asks")

    def test_actions_when_paused(self):
        e = errors(print_error=0x05008036)[0]
        paused = server.attention({"state": "PAUSE", "print_error": 0x05008036, "hms_errors": [e]}, "a1")
        self.assertEqual(paused[0]["actions"], ["resume", "stop", "ignore"])
        running = server.attention({"state": "RUNNING", "print_error": 0x05008036, "hms_errors": [e]}, "a1")
        self.assertEqual(running[0]["actions"], [])


if __name__ == "__main__":
    unittest.main()
