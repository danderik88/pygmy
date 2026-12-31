"""The printer's power relay: its state, and auto power off when a print is done."""
import sqlite3
import sys
import time

from core.lookup import link_of, printer_id
from core.registry import Registry
from core.schema import as_text
from errors import ToolError
from tools.accessories import accessories_load, accessory_link_reason, tool_accessory_command

registry = Registry()

AUTO_OFF_MODES = ("off", "end", "5", "15", "30", "60")  # "end" = cut as soon as a finished print sits idle
HOT_C = 50


def power_state(app, alias):
    """'on' or 'off' from the printer's power relay in Home Assistant; 'unknown' without one, or when HA cannot say."""
    acc = next((a for a in accessories_load(app) if a["kind"] == "power" and a["printer"] == alias), None)
    if acc is None or accessory_link_reason(app):
        return "unknown"
    app.acc.expire()
    with app.acc.lock:
        state = (app.acc.states.get(acc["entity_id"]) or {}).get("state")
    return state if state in ("on", "off") else "unknown"


def auto_off_get(app, alias):
    """This printer's auto power off mode; off unless the user chose one in its Options."""
    try:
        row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='auto_off'", (alias,)).fetchone()
    except (AttributeError, sqlite3.Error):
        return "off"
    return row[0] if row and row[0] in AUTO_OFF_MODES else "off"


@registry.tool("set_auto_off", "", control=True, app_only=True)
def tool_set_auto_off(app, args):
    """Choose when this printer's power relay is cut by itself (printers with a power accessory only)."""
    printer_id(app.cfg["printers"], args)
    alias, value = args["printer"], args.get("value")
    if not any(a["kind"] == "power" and a["printer"] == alias for a in accessories_load(app)):
        raise ToolError(f"{alias} has no power accessory: add one in Options first")
    if value not in AUTO_OFF_MODES:
        raise ToolError("value must be one of: " + ", ".join(AUTO_OFF_MODES))
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'auto_off', ?)", (alias, value))
    app.power_watch.pop(alias, None)
    return as_text({"printer": alias, "auto_off": value})


def auto_off_due(mode, idle_since, now, hot, drying, error, power):
    """(cut, reason): should the relay be cut now. Pure, so the timer rules are tested without a clock."""
    if mode not in AUTO_OFF_MODES or mode == "off":
        return False, "auto power off is off"
    if power != "on":
        return False, "the printer's power is not on"
    if idle_since is None:
        return False, "the printer is not idle"
    if error:
        return False, "the printer has an error waiting"
    if drying:
        return False, "an AMS is drying"
    if hot:
        return False, "the nozzle or bed is still hot"
    wait = 0 if mode == "end" else int(mode) * 60
    if now - idle_since < wait:
        return False, f"idle for less than {wait // 60} min"
    return True, "idle long enough" if wait else "the print is finished"


def _power_log(watch, why):
    if watch.get("why") != why:  # once per change: a tick every 15 s must not flood the log
        watch["why"] = why
        print(f"auto power off: {why}", file=sys.stderr, flush=True)


def power_tick(app, now):
    """One round of auto power off for every printer that has a mode set."""
    for alias in list(app.cfg["printers"]):
        mode = auto_off_get(app, alias)
        acc = next((a for a in accessories_load(app) if a["kind"] == "power" and a["printer"] == alias), None)
        if mode == "off" or acc is None:
            app.power_watch.pop(alias, None)
            continue
        watch = app.power_watch.setdefault(alias, {"idle_since": None, "seen_print": False, "cut_at": None, "why": None})
        down = accessory_link_reason(app)
        if down:
            watch["idle_since"] = None
            _power_log(watch, f"{alias}: skipped, {down}")
            continue
        try:
            raw = link_of(app.links, alias).snapshot()
        except Exception as err:  # a printer that does not answer: nothing to judge
            watch["idle_since"] = None
            _power_log(watch, f"{alias}: skipped, no status ({err})")
            continue
        power = power_state(app, alias)
        state = str(raw.get("state") or "").upper()
        if state in ("RUNNING", "PAUSE", "PREPARE"):
            watch["seen_print"], watch["saw_off"] = True, False
        elif state in ("FINISH", "FAILED") and not watch.get("saw_off"):
            # A finished state counts too: a restart must not forget the print. Not right after the relay came
            # back on (saw_off): the printer may still report the last print's FINISH.
            watch["seen_print"] = True
        busy = state in ("RUNNING", "PAUSE", "PREPARE") or raw.get("connected") is not True or power != "on" \
            or app.db.execute("SELECT 1 FROM locks WHERE printer=?", (alias,)).fetchone() is not None
        if busy:
            watch["idle_since"] = None
            if power != "on":
                watch["cut_at"] = None
                watch["seen_print"] = False  # the relay really went off: the next print starts afresh
                watch["saw_off"] = watch.get("saw_off") or power == "off"
        elif watch["idle_since"] is None:
            watch["idle_since"] = now
        temps = raw.get("temperatures") or {}
        hot = any(type(temps.get(k)) in (int, float) and temps[k] > HOT_C for k in ("nozzle", "bed"))
        drying = any(isinstance(u, dict) and u.get("drying") for u in raw.get("ams") or [])
        error = bool(raw.get("hms_errors") or raw.get("idle_error"))
        idle_since = watch["idle_since"] if (mode != "end" or watch["seen_print"]) else None
        if state == "FAILED":
            # The error text may still need reading, so a failed print is never cut. A print the user cancelled
            # blocks too, until the next print: accepted.
            _power_log(watch, f"{alias}: waiting, print failed, waiting for you")
            continue
        cut, why = auto_off_due(mode, idle_since, now, hot, drying, error, power)
        if not cut:
            _power_log(watch, f"{alias}: waiting, {why}")
            continue
        if watch["cut_at"] is not None and now - watch["cut_at"] < 120:
            continue  # the off is queued; Home Assistant has not reported it yet
        try:
            tool_accessory_command(app, {"id": acc["id"], "action": "off"})
        except ToolError as err:
            _power_log(watch, f"{alias}: could not cut power, {err}")
            continue
        watch["cut_at"] = now
        print(f"auto power off: {alias} cut ({why})", file=sys.stderr, flush=True)


def watch_power(app):
    while True:
        try:
            power_tick(app, time.monotonic())
        except Exception as err:  # the next round tries again
            print(f"auto power off: {err}", file=sys.stderr, flush=True)
        time.sleep(15)
