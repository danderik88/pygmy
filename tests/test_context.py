"""The App is the only state: what sets it at startup, and the old `server.<NAME>` names that read it."""
import threading
import dataclasses
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import installed, make_app, server  # noqa: E402
from core import db  # noqa: E402
from ha import bridge  # noqa: E402
from tools import devices, printers  # noqa: E402

OLD = server.OLD_STATE.split()


class Context(unittest.TestCase):
    def test_the_old_names_read_the_app(self):
        fields = {f.name for f in dataclasses.fields(server.App)}
        app = make_app()
        for current in (server.APP, app):
            with installed(current):
                for name in OLD:
                    self.assertIn(name.lower(), fields)
                    self.assertIs(getattr(server, name), getattr(current, name.lower()), name)
        with self.assertRaisesRegex(AttributeError, "no attribute 'NOTHING'"):
            server.NOTHING

    def test_every_old_name_is_still_used_by_a_test(self):
        """The list in server.py only gets shorter: delete a name when its last test has moved on."""
        text = "\n".join(p.read_text() for p in Path(__file__).parent.glob("*.py"))
        names = [*OLD, *(n for table in (server.OLD_BOUND, server.OLD_PLAIN) for _, names in table for n in names.split())]
        self.assertEqual([n for n in names if not re.search(rf"\b(server|srv)\.{n}\b", text)], [])

    def test_open_db_sets_the_app(self):
        with installed(make_app(db=None)) as app:
            server.open_db(":memory:")
            self.addCleanup(app.db.close)
            self.assertIsNotNone(app.db)
            self.assertIs(server.DB, app.db)

    def test_start_ha_and_notify_set_the_app(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", STATE_DIRECTORY=tmp), \
                installed(make_app(db_path=str(Path(tmp) / "state.db"))) as app, \
                mock.patch.object(bridge.mqtt, "HaBridge"), mock.patch.object(server.notify, "Notifier"), \
                mock.patch.object(bridge, "on_ha_mode", lambda *a, **k: None):
            server.start_ha()
            server.start_notify()
            self.assertIsNotNone(app.ha)
            self.assertIsNotNone(app.notifier)

    def test_main_fills_the_app(self):
        class Stop(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            env = {"PYGMY_MCP_TOKENS": "me=" + "t" * 40, "PYGMY_MCP_BIND": "127.0.0.1", "PYGMY_MCP_CONTROL": "1",
                   "PYGMY_MCP_PROFILES": tmp, "STATE_DIRECTORY": tmp, "PYGMY_OBICO_URL": "http://obico.invalid",
                   "PYGMY_LAN_BIND": "127.0.0.1"}
            with mock.patch.dict("os.environ", env, clear=True), installed(make_app(db=None)) as app, \
                    mock.patch.object(threading, "Thread") as thread, mock.patch.object(server.library, "setup"), \
                    mock.patch.object(db, "migrate_blobs"), mock.patch.object(printers, "start_links"), \
                    mock.patch.object(bridge, "start_ha"), mock.patch.object(devices, "start_notify", side_effect=Stop):
                with self.assertRaises(Stop):  # everything after this only starts listeners
                    server.main()
                self.addCleanup(app.db.close)
                self.assertEqual(app.db_path, str(Path(tmp) / "state.db"))
                self.assertIs(app.spaghetti_running, True)
                self.assertEqual([c.kwargs["target"].__name__ for c in thread.call_args_list],
                                 ["keep_streams", "watch_plates", "watch_power", "watch_spaghetti"])
                self.assertTrue(all(c.kwargs["args"] == (app,) for c in thread.call_args_list))

    def test_installed_swaps_and_restores(self):
        before = server.APP
        with installed(make_app()) as app:
            self.assertIs(server.APP, app)
        self.assertIs(server.APP, before)
        with self.assertRaises(ZeroDivisionError):
            with installed(make_app()) as app:
                server.open_db(":memory:")
                self.addCleanup(app.db.close)
                1 / 0
        self.assertIs(server.APP, before)

    def test_make_app(self):
        one, two = make_app(), make_app(links={"p1": "link"})
        self.assertEqual(one.cfg["printers"], {})
        self.assertEqual(one.db.execute("SELECT * FROM settings").fetchall(), [])
        self.assertEqual(two.links, {"p1": "link"})
        self.assertIsNot(one.power_watch, two.power_watch)
        one.acc.clock.now += 5
        self.assertEqual(one.acc.clock(), 1005.0)


if __name__ == "__main__":
    unittest.main()
