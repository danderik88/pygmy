"""Every fault code seen is kept, and error_log returns it."""
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
from pygmy import server  # noqa: E402
from printer_link import decode_faults  # noqa: E402


def seen(print_error, printer="a1"):
    raw = {"print_error": print_error, "hms_errors": decode_faults({"print_error": print_error})}
    server.attention(raw, printer)
    return raw


def log():
    return json.loads(server.tool_error_log({})[0]["text"])


class ErrorLog(unittest.TestCase):
    def setUp(self):
        server.open_db(":memory:")
        server.APP.error_code_writes.clear()

    def test_unknown_code_is_kept_once_per_minute(self):
        seen(0x0500C010)
        self.assertEqual([(r["code"], r["count"]) for r in log()], [("0500C010", 1)])
        seen(0x0500C010)
        self.assertEqual(log()[0]["count"], 1)

    def test_known_code_keeps_its_description(self):
        seen(0x05008062)
        row = log()[0]
        self.assertEqual(row["code"], "05008062")
        self.assertIn("Build plate marker", row["description"])


if __name__ == "__main__":
    unittest.main()
