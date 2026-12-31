"""Test kit: build an App with fakes and make it the server's shared state for one test."""
import contextlib
import dataclasses
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "src" / "pygmy"))
from pygmy import server  # noqa: E402


NO_GLOBAL = ("server", "instance_id")  # App fields that never had a global in server.py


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
    db = server.LockedDB(sqlite3.connect(":memory:", check_same_thread=False))
    db.executescript(server.SCHEMA)
    return db


def make_app(clock=None, **overrides):
    """An App with an in-memory database, no printers and a fake clock; `overrides` are App fields."""
    fields = {"cfg": {"printers": {}, "tokens": {}, "control": False}, "server": server, **overrides}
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
    """Point server.APP and every global that mirrors an App field at `app`; put the old ones back on exit."""
    new = {"APP": app, **{f.name.upper(): getattr(app, f.name) for f in dataclasses.fields(app) if f.name not in NO_GLOBAL}}
    old = {name: getattr(server, name) for name in new}
    vars(server).update(new)
    try:
        yield app
    finally:
        vars(server).update(old)
