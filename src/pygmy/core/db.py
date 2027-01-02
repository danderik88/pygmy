"""state.db: the tables, the columns added since, and the one connection every thread shares."""
import sqlite3
import threading

import library

SCHEMA = """
CREATE TABLE IF NOT EXISTS commands (key TEXT PRIMARY KEY, printer TEXT, action TEXT, params TEXT, outcome TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS locks (printer TEXT PRIMARY KEY, key TEXT);
CREATE TABLE IF NOT EXISTS tokens (hash TEXT PRIMARY KEY, printer TEXT, action TEXT, params TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS uploads (file_id INTEGER PRIMARY KEY, name TEXT, model TEXT, nozzle TEXT, filament TEXT, time_s INTEGER, weight_g REAL);
CREATE TABLE IF NOT EXISTS files (file_id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS settings (printer TEXT, key TEXT, value TEXT, PRIMARY KEY (printer, key));
CREATE TABLE IF NOT EXISTS print_requests (id INTEGER PRIMARY KEY, printer TEXT, url TEXT, created REAL, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS queue (id INTEGER PRIMARY KEY, printer TEXT, file_id INTEGER, own INTEGER, created REAL);
CREATE TABLE IF NOT EXISTS models (request_id INTEGER PRIMARY KEY, data BLOB);
CREATE TABLE IF NOT EXISTS model_library (id INTEGER PRIMARY KEY, name TEXT, size INTEGER, added REAL, data BLOB);
CREATE TABLE IF NOT EXISTS prints (id INTEGER PRIMARY KEY, printer TEXT, name TEXT, source TEXT, file_id TEXT, started REAL, result TEXT, closed INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS error_codes (printer TEXT, code TEXT, description TEXT, first_seen REAL, last_seen REAL, count INTEGER, PRIMARY KEY (printer, code));
"""


class LockedDB:
    """A sqlite3.Connection safe to share across HTTP threads: one global lock."""

    # ponytail: one global lock, per-thread connections if contention ever matters.
    class Rows(list):
        def __init__(self, rows, lastrowid, rowcount):
            super().__init__(rows)
            self.lastrowid = lastrowid
            self.rowcount = rowcount

        def fetchone(self):
            return self[0] if self else None

        def fetchall(self):
            return list(self)

    def __init__(self, conn):
        self.conn = conn
        self._lock = threading.RLock()

    def execute(self, *a):
        with self._lock:
            cur = self.conn.execute(*a)
            return self.Rows(cur.fetchall(), cur.lastrowid, cur.rowcount)

    def commit(self):
        with self._lock:
            self.conn.commit()

    def __enter__(self):
        self._lock.acquire()
        return self.conn.__enter__()

    def __exit__(self, *e):
        try:
            return self.conn.__exit__(*e)
        finally:
            self._lock.release()

    def __getattr__(self, name):
        return getattr(self.conn, name)


def open_db(app, path):
    """Open (or create) the database as `app.db`, with the current tables and columns."""
    app.db = LockedDB(sqlite3.connect(path, check_same_thread=False))
    app.db.executescript(SCHEMA)
    # Databases made by older versions lack these columns; on newer ones ALTER fails and is skipped.
    for sql in ("ALTER TABLE prints ADD COLUMN closed INTEGER DEFAULT 0",
                "ALTER TABLE uploads ADD COLUMN plate TEXT",
                "ALTER TABLE uploads ADD COLUMN feed TEXT",
                "ALTER TABLE print_requests ADD COLUMN status TEXT DEFAULT 'pending'",
                "ALTER TABLE print_requests ADD COLUMN file_id INTEGER",
                "ALTER TABLE print_requests ADD COLUMN note TEXT",
                "ALTER TABLE print_requests ADD COLUMN plates TEXT",
                "ALTER TABLE print_requests ADD COLUMN next_plate INTEGER DEFAULT 0",
                "ALTER TABLE print_requests ADD COLUMN source TEXT DEFAULT 'link'",
                "ALTER TABLE print_requests ADD COLUMN file_name TEXT",
                "ALTER TABLE print_requests ADD COLUMN file_size INTEGER",
                "ALTER TABLE print_requests ADD COLUMN reply TEXT",
                "ALTER TABLE print_requests ADD COLUMN copies INTEGER DEFAULT 1",
                "ALTER TABLE print_requests ADD COLUMN engine TEXT DEFAULT 'orca'",
                "ALTER TABLE print_requests ADD COLUMN choices TEXT",
                "ALTER TABLE print_requests ADD COLUMN slot TEXT",
                "ALTER TABLE print_requests ADD COLUMN facts TEXT",
                "ALTER TABLE print_requests ADD COLUMN stage TEXT",
                "ALTER TABLE print_requests ADD COLUMN slots TEXT"):
        try:
            app.db.execute(sql)
        except sqlite3.OperationalError:
            pass
    app.db.execute("UPDATE print_requests SET status='done' WHERE done=1 AND status='pending'")
    app.db.commit()


def migrate_blobs(app):
    """Move old `files` BLOBs to the folder, drop uploads rows left without a file."""
    if app.db is None:
        return
    with app.db:
        for file_id, data in app.db.execute("SELECT file_id, data FROM files").fetchall():
            library.save(file_id, data)
        app.db.execute("DELETE FROM files")
        for (file_id,) in app.db.execute("SELECT file_id FROM uploads").fetchall():
            if not library.exists(file_id):
                app.db.execute("DELETE FROM uploads WHERE file_id=?", (file_id,))
