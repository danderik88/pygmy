import sqlite3
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
from core import commands  # noqa: E402
from tools import status  # noqa: E402


class LateStop(unittest.TestCase):
    """Klipper stops only after its start routine: the Stop comes back 'unknown' and must not block the next print."""

    def setUp(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE locks (printer TEXT PRIMARY KEY, key TEXT)")
        db.execute("CREATE TABLE commands (key TEXT PRIMARY KEY, printer TEXT, action TEXT, params TEXT, outcome TEXT, detail TEXT)")
        db.execute("CREATE TABLE settings (printer TEXT, key TEXT, value TEXT)")
        self.db = db
        self.state ={"connected": True, "state": "FAILED"}
        self.link = mock.Mock(spec=server.MoonrakerLink)
        self.enterContext(installed(make_app(db=db, cfg={"printers": {"e3k": "x"}, "tokens": {}, "control": True})))
        for p in (mock.patch.object(commands, "read_status", lambda links, a: self.state),
                  mock.patch.object(commands, "link_of", lambda links, a: self.link)):
            p.start()
            self.addCleanup(p.stop)

    def lock(self, action):
        self.db.execute("INSERT INTO commands VALUES ('k1','e3k',?,'{}','unknown','x')", (action,))
        self.db.execute("INSERT INTO locks VALUES ('e3k','k1')")

    def locked(self):
        return self.db.execute("SELECT 1 FROM locks WHERE printer='e3k'").fetchone() is not None

    def test_a_stop_that_took_effect_late_releases_the_lock_for_the_next_command(self):
        self.lock("stop")
        server.assert_unlocked("e3k", "start")
        self.assertFalse(self.locked())

    def test_an_unknown_start_still_needs_a_recheck(self):
        self.lock("start")
        with self.assertRaises(server.ToolError):
            server.assert_unlocked("e3k", "start")
        self.assertTrue(self.locked())

    def test_a_stop_on_a_disconnected_printer_keeps_the_lock(self):
        self.lock("stop")
        self.state = {"connected": False}
        with self.assertRaises(server.ToolError):
            server.assert_unlocked("e3k", "start")
        self.assertTrue(self.locked())

    def test_a_bambu_printer_keeps_its_lock_after_an_unknown_stop(self):
        self.link = object()
        self.lock("stop")
        with self.assertRaises(server.ToolError):
            server.assert_unlocked("e3k", "start")
        self.assertTrue(self.locked())

    def test_the_screen_does_not_call_the_printer_busy_for_a_stop_that_settled(self):
        self.lock("stop")
        with mock.patch.object(commands, "blocked_reason", lambda c, raw: None), \
                mock.patch.object(commands, "load_profile", lambda app, a: {}), \
                mock.patch.object(status, "printer_filaments", lambda app, a, r: []), \
                mock.patch.object(status, "app_names_models", lambda app: ({}, {})), \
                mock.patch.object(status, "flow_cali_shown", lambda app, a, r: False), \
                mock.patch.object(status, "profile_of", lambda app, a: None):
            server.LINKS["e3k"] = self.link
            self.link.snapshot.side_effect = lambda: dict(self.state)
            info = server.tool_printer_info({"printer": "e3k"})
        self.assertIn('"free": true', info[0]["text"])
        self.assertFalse(self.locked())

    def test_recheck_still_works_by_hand(self):
        self.lock("start")
        self.state = {"connected": True, "state": "RUNNING"}
        reply = server.tool_recheck({"printer": "e3k"})
        self.assertIn("confirmed", reply[0]["text"])
        self.assertFalse(self.locked())


if __name__ == "__main__":
    unittest.main()
