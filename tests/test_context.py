"""The App context and the server globals are two views of the same state."""
import dataclasses
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from testkit import NO_GLOBAL, installed, make_app, server  # noqa: E402
from ha import bridge  # noqa: E402

FIELDS = [f.name for f in dataclasses.fields(server.App) if f.name not in NO_GLOBAL]


def view():
    return {name: getattr(server, name) for name in ["APP", *(f.upper() for f in FIELDS)]}


class Context(unittest.TestCase):
    def assertSameView(self, before):
        for name, value in view().items():
            self.assertIs(value, before[name], name)

    def assertInStep(self):
        for name in FIELDS:
            self.assertIs(getattr(server, name.upper()), getattr(server.APP, name), name)

    def test_globals_are_the_app_fields(self):
        self.assertIs(server.CFG, server.APP.cfg)
        self.assertIs(server.APP.server, server)  # what ha/ calls back is this very module, not a second copy
        # DB, HA and the like may have been set by hand by an older test, so only the never-rebound ones here.
        for name in FIELDS:
            if name not in ("db", "db_path", "ha", "notifier", "spaghetti_running"):
                self.assertIs(getattr(server, name.upper()), getattr(server.APP, name), name)

    def test_open_db_keeps_both_views(self):
        with installed(make_app(db=None)) as app:
            server.open_db(":memory:")
            self.addCleanup(app.db.close)
            self.assertIsNotNone(app.db)
            self.assertIs(server.DB, app.db)

    def test_start_ha_and_notify_keep_both_views(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict("os.environ", STATE_DIRECTORY=tmp), \
                installed(make_app(db_path=str(Path(tmp) / "state.db"))) as app, \
                mock.patch.object(bridge.mqtt, "HaBridge"), mock.patch.object(server.notify, "Notifier"), \
                mock.patch.object(bridge, "on_ha_mode", lambda *a, **k: None):
            server.start_ha()
            server.start_notify()
            self.assertIsNotNone(app.ha)
            self.assertIsNotNone(app.notifier)
            self.assertInStep()

    def test_main_keeps_both_views(self):
        class Stop(Exception):
            pass

        with tempfile.TemporaryDirectory() as tmp:
            env = {"PYGMY_MCP_TOKENS": "me=" + "t" * 40, "PYGMY_MCP_BIND": "127.0.0.1", "PYGMY_MCP_CONTROL": "1",
                   "PYGMY_MCP_PROFILES": tmp, "STATE_DIRECTORY": tmp, "PYGMY_OBICO_URL": "http://obico.invalid",
                   "PYGMY_LAN_BIND": "127.0.0.1"}
            with mock.patch.dict("os.environ", env, clear=True), installed(make_app(db=None)) as app, \
                    mock.patch.object(server.threading, "Thread"), mock.patch.object(server.library, "setup"), \
                    mock.patch.object(server, "migrate_blobs"), mock.patch.object(server, "start_links"), \
                    mock.patch.object(server, "start_ha"), mock.patch.object(server, "start_notify", side_effect=Stop):
                with self.assertRaises(Stop):  # everything after this only starts listeners
                    server.main()
                self.addCleanup(app.db.close)
                self.assertEqual(app.db_path, str(Path(tmp) / "state.db"))
                self.assertIs(app.spaghetti_running, True)
                self.assertInStep()

    def test_installed_swaps_and_restores(self):
        before = view()
        app = make_app()
        with installed(app):
            self.assertIs(server.APP, app)
            self.assertInStep()
        self.assertSameView(before)

    def test_installed_restores_after_an_exception(self):
        before = view()
        with self.assertRaises(ZeroDivisionError):
            with installed(make_app()):
                server.open_db(":memory:")
                1 / 0
        self.assertSameView(before)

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
