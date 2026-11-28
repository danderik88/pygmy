"""Ignore answers the print_error popup the print paused on. Run: python3 -m unittest discover -s tests"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import server  # noqa: E402
from printer_link import build_command  # noqa: E402

POPUP = 83918946  # 0x05008062: build plate marker not read


class FakeLink:
    """A Bambu link: the report reads back, a command leaves and the print continues."""

    def __init__(self):
        self.state = {}
        self.sent = []

    def snapshot(self):
        return json.loads(json.dumps(self.state))

    def command(self, action, **params):
        self.sent.append(action)
        self.state["state"] = "RUNNING"
        return True


class IgnorePopup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "a1.json").write_text(json.dumps({"command_timeout_s": 0.5, "supports": {}}))
        server.CFG.update(printers={"a1": 1}, tokens={}, control=True, profiles=str(tmp))
        server.open_db(str(tmp / "state.db"))
        self.link = FakeLink()
        server.LINKS["a1"] = self.link

    def tearDown(self):
        server.DB.close()
        server.LINKS.clear()
        server.CFG.pop("control", None)
        self.tmp.cleanup()

    def test_payload_answers_the_popup(self):
        self.assertEqual(build_command("ignore", print_error=POPUP, job_id="1234"), {"print": {
            "command": "ignore", "err": "05008062", "param": "reserve",
            "job_id": "1234", "sequence_id": "0"}})

    def test_refused_when_not_paused(self):
        self.link.state = {"connected": True, "state": "RUNNING", "print_error": 0}
        with self.assertRaisesRegex(server.ToolError, "Nothing to ignore"):
            server.execute("a1", "ignore", {}, "ignore-key-1")
        self.assertEqual(self.link.sent, [])

    def test_paused_on_an_error_sends_ignore(self):
        self.link.state = {"connected": True, "state": "PAUSE", "print_error": POPUP, "job_id": "1234"}
        result = server.execute("a1", "ignore", {}, "ignore-key-2")
        self.assertEqual(result["outcome"], "confirmed")
        self.assertEqual(self.link.sent, ["ignore"])

    def test_app_shows_the_button_in_the_alert_box(self):
        app = (ROOT / "src" / "pygmy" / "app.html").read_text()
        self.assertIn('<button class="btn" data-al="ignore">Ignore warning</button>', app)
        self.assertNotIn("Ignore warning and continue", app)


if __name__ == "__main__":
    unittest.main()
