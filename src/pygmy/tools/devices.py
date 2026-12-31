"""The devices that hold a key to Pygmy (list, add, remove, pairing requests) and Pygmy's own alerts.

These tools open their own connection to state.db (`app.db_path`): `devices.py` and `notify.py` take a plain sqlite3 one.
"""
import os
import sqlite3

import devices
import notify
import onboard
from core.registry import Registry
from core.schema import as_text
from errors import ToolError
from tools.camera import latest_frame, store_photo
from tools.printers import store_path
from tools.status import status_dict

registry = Registry()


# --- Devices and pairing requests ---

def tool_devices(app, name, args):
    if not app.db_path:
        raise ToolError("devices need Pygmy in control mode")
    builtin = list(app.cfg["tokens"])
    db = sqlite3.connect(app.db_path)
    try:
        added = {}
        if name == "device_add":
            added = devices.add(db, args.get("name"), builtin, args.get("origin"))
        elif name == "device_remove":
            devices.remove(db, args.get("name"), builtin)
        elif name == "device_cancel":
            devices.cancel(args.get("name"))
        return as_text({**added, "devices": devices.listing(db, builtin, getattr(app.request, "machine", None))})
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


for _name in ("device_list", "device_add", "device_remove", "device_cancel"):
    registry.tool(_name, "", control=True, app_only=True)(lambda app, args, name=_name: tool_devices(app, name, args))


@registry.tool("pair_requests", "", {"required": []}, control=True, app_only=True)
def tool_pair_requests(app, args):
    if not app.db_path:
        return as_text([])
    db = sqlite3.connect(app.db_path)
    try:
        return as_text(devices.pending(db=db))
    finally:
        db.close()


@registry.tool("pair_answer", "", {"required": []}, control=True, app_only=True)
def tool_pair_answer(app, args):
    if not app.db_path:
        raise ToolError("devices need Pygmy in control mode")
    db = sqlite3.connect(app.db_path)
    try:
        return as_text(devices.answer(db, args.get("id"), args.get("allow") is True, list(app.cfg["tokens"]),
                                         getattr(app.request, "machine", None)))
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


# --- Pygmy's own alerts ---

def tool_notify(app, name, args):
    if not app.db_path:
        raise ToolError("notifications need Pygmy in control mode")
    db = sqlite3.connect(app.db_path)
    try:
        return as_text(notify.app_call(db, name, args))
    except ValueError as err:
        raise ToolError(str(err))
    finally:
        db.close()


for _name in ("notify_get", "notify_set", "push_subscribe", "push_remove", "notify_test"):
    registry.tool(_name, "", control=True, app_only=True)(lambda app, args, name=_name: tool_notify(app, name, args))


def start_notify(app):
    """Pygmy's own alerts (Web Push, Telegram): they need state.db for settings and subscriptions."""
    if not app.db_path:
        return
    def name(alias):
        return (onboard.load_store(store_path()).get(alias) or {}).get("name")
    app.notifier = notify.Notifier(app.db_path, lambda: list(app.cfg["printers"]), lambda alias: status_dict(app, {"printer": alias}),
                                   name, os.environ.get("PYGMY_HA_LANG", "en"), os.environ.get("PYGMY_PUBLIC_URL", ""),
                                   # /photo/ needs no token (unguessable id), so the phone opens the push image itself,
                                   # on the same public base the notification already uses.
                                   photo=lambda alias: latest_frame(app, alias, 10.0),
                                   photo_url=lambda jpeg: store_photo(app, jpeg, os.environ.get("PYGMY_PUBLIC_URL") or None))
    app.notifier.start()
