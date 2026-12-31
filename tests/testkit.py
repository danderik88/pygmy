"""Test kit: build an App with fakes and make it the server's shared state for one test."""
import contextlib
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import server  # noqa: E402
from core.db import LockedDB, SCHEMA  # noqa: E402


class FakeClock:
    """A clock that moves only when the test sets `now`."""

    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


class FakeLink:
    """A connected printer: `state` is what it reports, and the test changes it at will."""

    def __init__(self, state=None):
        self.state = {} if state is None else state

    def snapshot(self):
        return self.state


def set_ha_mode(app, mode):
    """Settings > Home Assistant: "off", "integration" (the default) or "mqtt"."""
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'ha_mode', ?)", (mode,))


def memory_db():
    db = LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
    db.executescript(SCHEMA)
    return db


def make_app(clock=None, **overrides):
    """An App with an in-memory database, no printers and a fake clock for the accessories; `overrides` are App fields.
    `clock` is also the one the moves read (`app.clock`); without it they read the real one."""
    fields = {"cfg": {"printers": {}, "tokens": {}, "control": False}, "tools": server.TOOLS, "app_tools": server.APP_TOOLS, **overrides}
    if clock:
        fields["clock"] = clock
    if "db" not in fields:
        fields["db"] = memory_db()
    app = server.App(**fields)
    if app.acc is None:
        app.acc = server.AccessoryLink(app, clock=clock or FakeClock())
    if app.announcer is None:
        app.announcer = server.announce.Announcer()  # silent: it starts only with a port in cfg
    return app


@contextlib.contextmanager
def installed(app):
    """Make `app` the server's App: `server.APP`, and with it `server.CFG`, `server.DB` and every other name of a field.
    The old one is back on exit."""
    old, server.APP = server.APP, app
    try:
        yield app
    finally:
        server.APP = old
