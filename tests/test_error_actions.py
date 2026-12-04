"""Bambu's per-code action list rides on each decoded fault."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import printer_link  # noqa: E402


class ErrorActions(unittest.TestCase):
    def test_bundled_print_error(self):
        self.assertEqual(printer_link.decode_faults({"print_error": 0x07FF8007}, "039")[0]["actions"], [7, 8])

    def test_unknown_model_or_code_gets_empty(self):
        self.assertEqual(printer_link.decode_faults({"print_error": 0x07FF8007}, None)[0]["actions"], [])
        self.assertEqual(printer_link.decode_faults({"print_error": 0x07FF8999}, "039")[0]["actions"], [])

    def test_default_and_hms_keys(self):
        cat = {"actions": {"default": {"07FF8007": [1], "0C0003000002000C": [3]}, "039": {"07FF8007": [7, 8]}}}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "e.json"
            path.write_text(json.dumps(cat))
            old = printer_link.CATALOGUE_PATH
            printer_link.CATALOGUE_PATH = path
            try:
                pe = {"print_error": 0x07FF8007}
                self.assertEqual(printer_link.decode_faults(pe, None)[0]["actions"], [1])
                self.assertEqual(printer_link.decode_faults(pe, "039")[0]["actions"], [7, 8])
                hms = {"hms": [{"attr": 0x0C000300, "code": 0x0002000C}]}
                self.assertEqual(printer_link.decode_faults(hms, "039")[0]["actions"], [3])
            finally:
                printer_link.CATALOGUE_PATH = old


if __name__ == "__main__":
    unittest.main()
