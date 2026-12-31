"""Who is calling: the machine keys of PYGMY_MCP_TOKENS and the keys of the devices added from the app."""
import hmac
import sqlite3

import devices


def machine(app, header):
    """Name of the machine owning the bearer token of this Authorization header, or None."""
    header = header.encode()
    found = None
    for name, token in app.cfg["tokens"].items():
        if hmac.compare_digest(header, b"Bearer " + token.encode()):
            found = name
    if found is None and app.db_path and header.startswith(b"Bearer "):
        name = devices.cached_check(header[7:].decode(errors="replace"))
        if name is not devices.UNKNOWN:
            found = name
        else:
            try:
                db = sqlite3.connect(app.db_path)
                try:
                    found = devices.check(db, header[7:].decode(errors="replace"))
                finally:
                    db.close()
            except sqlite3.Error:
                found = None
    return found


def refuse(h):
    """No such route: 401 to a stranger, 405 to a known machine."""
    h.close_connection = True
    h.reply(401 if h.machine() is None else 405)
