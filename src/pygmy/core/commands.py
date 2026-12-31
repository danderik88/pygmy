"""The command core: every command that reaches a printer goes through `execute` or `run_direct`.

- An idempotency key is sent at most once; the same key again gives the stored answer.
- `execute` waits for the effect. An outcome that was not seen locks the printer until `tool_recheck` (or, in a few
  safe cases, `assert_unlocked`) settles it. Pause and stop are never refused by the lock.
- What cannot be undone needs a confirm token: single use, for one printer and one action, valid for TOKEN_TTL_S.
- No profile, no limit or no source for it: no command.

`app.command_lock` is not reentrant: nothing called from `execute` or `run_direct` may take it.
"""
import hashlib
import json
import os
import secrets
import time
from pathlib import Path

import ftps
import onboard
from core.lookup import link_of, printer_id, read_status
from core.schema import as_text
from errors import ToolError
from moonraker_link import MoonrakerLink
from printer_link import as_int
from tools.printers import profile_of, store_path

TOKEN_TTL_S = 120
POLL_S = 0.25
DEFAULT_TIMEOUT_S = 15
UNKNOWN = "esito non osservato: usa recheck, nessun reinvio automatico"
NOTICE_SEVERITIES = (3, 4)  # HMS "common" / "info": a notice (e.g. SD card full), never a fault that blocks the printer

# Bambu gcode_state values; `from` is the precondition, `to` the observed outcome.
ACTIONS = {
    "pause": {"from": ("RUNNING",), "to": ("PAUSE",)},
    "resume": {"from": ("PAUSE",), "to": ("RUNNING",)},
    "ignore": {"from": ("PAUSE",), "to": ("RUNNING",)},
    "stop": {"from": ("RUNNING", "PAUSE", "PREPARE"), "to": ("FAILED", "IDLE", "FINISH")},
    "temperature": {"from": None, "to": None},
    "start": {"from": ("IDLE", "FINISH", "FAILED"), "to": ("PREPARE", "RUNNING")},
}


# --- What the profile allows ---

def load_profile(app, alias):
    try:
        return json.loads((Path(app.cfg["profiles"]) / f"{alias}.json").read_text())
    except (OSError, ValueError, KeyError):
        pass
    entry = onboard.load_store(store_path()).get(alias) if os.environ.get("STATE_DIRECTORY") else None
    profile = entry and onboard.model_profile(entry.get("model"), entry.get("enclosure"), profile_of(app, alias))
    if profile and entry.get("limits"):  # Klipper: read from printer.cfg when added
        profile = onboard.apply_cfg_limits(profile, entry["limits"])
    if not profile:
        raise ToolError(f"Profilo di {alias} mancante o non valido: comando rifiutato")
    return profile


def require_support(app, alias, action):
    if load_profile(app, alias).get("supports", {}).get(action) is not True:
        raise ToolError(f"This printer's profile does not allow {action}")


def limit_value(limits, name):
    entry = limits.get(name)
    value = entry.get("value") if isinstance(entry, dict) else None
    source = entry.get("source") if isinstance(entry, dict) else None
    if type(value) not in (int, float) or not (isinstance(source, str) and source.strip()):
        raise ToolError(f"Limite {name} senza valore o fonte nel profilo: comando rifiutato")
    return value


def check_temperature(app, alias, heater, target):
    """Validate against the profile and return the one-step ceiling."""
    if heater == "chamber":
        return check_chamber(app, alias, target)
    if heater not in ("nozzle", "bed"):
        raise ToolError("heater deve essere nozzle o bed")
    if type(target) is not int:
        raise ToolError("target deve essere un intero in gradi Celsius")
    limits = load_profile(app, alias).get("limits", {})
    maximum = limit_value(limits, f"{heater}_max_c")
    ceiling = limit_value(limits, f"{heater}_confirm_above_c")
    if not 0 <= target <= maximum:
        raise ToolError(f"Temperatura fuori limite: massimo {maximum} gradi per {heater}")
    return ceiling


def check_chamber(app, alias, target):
    """A chamber target: only for a heater the printer reports (Klipper heater_generic), within its own range.
    Ceiling 0: heating the chamber always asks for a confirmation; 0 turns it off."""
    if type(target) is not int:
        raise ToolError("The chamber target must be a whole number of °C")
    box = read_status(app.links, alias).get("chamber_heater")
    if not isinstance(box, dict):
        raise ToolError("This printer reports no chamber heater Pygmy can drive")
    lo, hi = box.get("min"), box.get("max")
    if type(lo) not in (int, float) or type(hi) not in (int, float):
        raise ToolError("The chamber heater's range is not in the printer's config: no target is sent")
    if target != 0 and not lo <= target <= hi:
        raise ToolError(f"Chamber target out of range: the printer's config allows {lo:g} to {hi:g} °C (0 turns it off)")
    return 0


# --- The lock after an unknown outcome ---

def assert_unlocked(app, alias, action=None):
    """Pause and stop are safety commands: an unknown last outcome must never refuse them."""
    if action in ("pause", "stop"):
        return
    row = app.db.execute("SELECT c.action FROM locks l JOIN commands c ON c.key=l.key WHERE l.printer=?", (alias,)).fetchone()
    if row and row[0] in ("stop", "pause", "resume") and isinstance(link_of(app.links, alias), MoonrakerLink):
        # Klipper acts on these only once its start routine is over, so the answer came late: read the state now.
        # A Bambu printer keeps its lock: there an unknown outcome really is unknown, and recheck is the way out.
        try:
            settle_lock(app, alias)
            return
        except ToolError:
            pass
    if row and row[0] == "start" and not isinstance(link_of(app.links, alias), MoonrakerLink):
        # A start the printer never ran leaves it idle: nothing is going to happen, so release instead of
        # leaving "busy" on a printer that is doing nothing. A printer that is preparing or printing keeps the lock.
        try:
            if read_status(app.links, alias).get("state") in ("IDLE", "FINISH", "FAILED"):
                settle_lock(app, alias)
                return
        except ToolError:
            pass
    if row or app.db.execute("SELECT 1 FROM locks WHERE printer=?", (alias,)).fetchone():
        raise ToolError(f"The last command on {alias} has an unknown outcome: run recheck before sending another")


def settle_lock(app, alias):
    """Read the printer again for the command left with an unknown outcome and release the lock. Nothing is resent."""
    lock = app.db.execute("SELECT key FROM locks WHERE printer=?", (alias,)).fetchone()
    if lock is None:
        return None
    raw = read_status(app.links, alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} ancora disconnessa: blocco mantenuto")
    action, params = app.db.execute("SELECT action, params FROM commands WHERE key=?", lock).fetchone()
    params = json.loads(params) if params else {}
    outcome = "confirmed" if observed(action, params, raw) else "not_applied"
    return finish(app, lock[0], alias, action, params, outcome, f"stato riletto: {raw.get('state')}")


def blocked_reason(action, raw):
    if raw.get("connected") is not True:
        return "The printer is not connected"
    allowed = ACTIONS[action]["from"]
    if allowed and raw.get("state") not in allowed:
        return f"Not possible while the printer is {raw.get('state')}"
    faults = [e for e in raw.get("hms_errors") or [] if e.get("severity") not in NOTICE_SEVERITIES]
    if action == "start" and faults:
        details = "; ".join(str(e.get("description") or e.get("code")) for e in faults)
        return f"The printer reports HMS errors: {details}"
    return None


def observed(action, params, raw):
    if raw.get("connected") is not True:
        return False
    if action == "temperature":
        heater, target = params.get("heater"), params.get("target")
        if heater is None or target is None:
            return False
        value = (raw.get("temperatures") or {}).get(f"{heater}_target")
        return type(value) in (int, float) and abs(value - target) <= 1
    return raw.get("state") in ACTIONS[action]["to"]


# --- Idempotency keys ---

def save(app, key, alias, action, params, outcome, detail):
    app.db.execute(
        "INSERT OR REPLACE INTO commands VALUES (?,?,?,?,?,?)",
        (key, alias, action, json.dumps(params, sort_keys=True), outcome, detail),
    )


def finish(app, key, alias, action, params, outcome, detail):
    with app.db:
        save(app, key, alias, action, params, outcome, detail)
        app.db.execute("DELETE FROM locks WHERE printer=?", (alias,))
    return {"printer": alias, "action": action, "outcome": outcome, "detail": detail}


def replay_of(app, key, alias, action, params):
    row = app.db.execute("SELECT printer, action, params, outcome, detail FROM commands WHERE key=?", (key,)).fetchone()
    if row is None:
        return None
    same_params = params is None or row[2] == json.dumps(params, sort_keys=True)
    if (row[0], row[1]) != (alias, action) or not same_params:
        raise ToolError("idempotency_key gia' usata per un comando diverso")
    return {"printer": alias, "action": action, "outcome": row[3], "detail": row[4], "replayed": True}


# --- Confirm tokens ---

def issue_token(app, alias, action, params, summary, **extra):
    token = secrets.token_urlsafe(32)
    now = time.time()
    with app.db:
        app.db.execute("DELETE FROM tokens WHERE expires<=?", (now,))
        app.db.execute(
            "INSERT INTO tokens VALUES (?,?,?,?,?)",
            (hashlib.sha256(token.encode()).hexdigest(), alias, action, json.dumps(params, sort_keys=True), now + TOKEN_TTL_S),
        )
    return as_text({"printer": alias, "summary": summary, "confirm_token": token, "expires_in_s": TOKEN_TTL_S, **extra})


def consume_token(app, token, alias, action):
    if not isinstance(token, str):
        raise ToolError("Token di conferma mancante")
    digest = hashlib.sha256(token.encode()).hexdigest()
    with app.db:
        row = app.db.execute(
            "SELECT params FROM tokens WHERE hash=? AND printer=? AND action=? AND expires>?",
            (digest, alias, action, time.time()),
        ).fetchone()
        if row:
            app.db.execute("DELETE FROM tokens WHERE hash=?", (digest,))
    if row is None:
        raise ToolError("Token di conferma non valido, scaduto o per un altro comando")
    return json.loads(row[0])


def peek_token(app, token, alias, action):
    """The params a valid token carries, without using it; None when it is not valid."""
    if not isinstance(token, str):
        return None
    row = app.db.execute("SELECT params FROM tokens WHERE hash=? AND printer=? AND action=? AND expires>?",
                         (hashlib.sha256(token.encode()).hexdigest(), alias, action, time.time())).fetchone()
    return json.loads(row[0]) if row else None


# --- Commands whose effect is awaited ---

def wait_for_outcome(app, alias, action, params):
    """Return the last state seen and whether the expected state was observed."""
    profile = load_profile(app, alias)
    limit = profile.get(f"{action}_timeout_s", profile.get("command_timeout_s", DEFAULT_TIMEOUT_S))
    deadline = time.monotonic() + float(limit)
    started = time.time() - 5  # margin: the reply may be stamped just before the wait starts
    state = None
    while time.monotonic() < deadline:
        try:
            raw = read_status(app.links, alias)
        except ToolError:
            time.sleep(POLL_S)
            continue
        state = raw.get("state")
        if observed(action, params, raw):
            return state, True
        if action == "start":
            # A printer that answered "fail" will not start: end now instead of outliving the client timeout.
            try:
                reply = getattr(link_of(app.links, alias), "start_reply", None)
            except ToolError:
                reply = None
            if isinstance(reply, dict) and reply.get("at", 0) >= started and reply.get("result") == "fail":
                return state, False
        time.sleep(POLL_S)
    return state, False


def send_command(app, key, alias, action, params, raw):
    if action == "start":
        from tools import print_send  # here, not at the top: it needs the filament and queue tools, which import this module
        return print_send.send_start(app, alias, params, raw)
    # Not sent means not retried: the lock stays and recheck decides.
    if not link_of(app.links, alias).command(action, **(params or {})):
        raise ToolError("Comando non partito")


def execute(app, alias, action, params, key, token=None, extra=None):
    """Send at most one command for this key. `params` is None when the token carries it; `extra` is added to them."""
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with app.command_lock:
        previous = replay_of(app, key, alias, action, params)
        if previous:
            return previous
        assert_unlocked(app, alias, action)
        if token is not None:
            params = consume_token(app, token, alias, action)
            if extra:
                params = {**params, **extra}
        elif params is None and action in ("start", "stop", "temperature"):
            raise ToolError("token mancante o scaduto: rifai prepare_...")
        raw = read_status(app.links, alias)
        if action == "resume" and raw.get("resume_blocked"):
            raise ToolError("Pause expired: Klipper turned off the motors and heaters, this print can't be resumed. Cancel it.")
        if action == "ignore" and (isinstance(link_of(app.links, alias), MoonrakerLink)
                                   or raw.get("state") != "PAUSE" or not as_int(raw.get("print_error"))):
            raise ToolError("Nothing to ignore: the printer is not paused on an error")
        reason = blocked_reason(action, raw)
        if reason:
            with app.db:
                save(app, key, alias, action, params, "rejected", reason)
            return {"printer": alias, "action": action, "outcome": "rejected", "detail": reason}
        # Locked before sending: a crash after the POST must not leave the printer free for new commands.
        with app.db:
            save(app, key, alias, action, params, "unknown", UNKNOWN)
            app.db.execute("INSERT OR REPLACE INTO locks VALUES (?,?)", (alias, key))
        try:
            send_command(app, key, alias, action, params, raw)
        except ftps.UploadError as err:
            # Nothing was started: the upload failed before project_file.
            return finish(app, key, alias, action, params, "rejected", str(err))
        except ToolError:
            return {"printer": alias, "action": action, "outcome": "unknown", "detail": UNKNOWN}
        state, seen = wait_for_outcome(app, alias, action, params)
        if action == "start":
            from tools import print_send
            print_send.record_start(app, alias, params)
        if seen:
            if action == "start":
                print_send.start_confirmed(app, alias, params)
            return finish(app, key, alias, action, params, "confirmed", f"osservato stato {state}")
        note = print_send.start_not_seen_note(app, alias, params) if action == "start" else ""
        return {"printer": alias, "action": action, "outcome": "unknown", "detail": f"{note}; {UNKNOWN}" if note else UNKNOWN}


def command_reply(result):
    if result["outcome"] != "confirmed":
        raise ToolError(f"{result['action']} su {result['printer']}: {result['outcome']}, {result['detail']}")
    return as_text(result)


def simple_command(action):
    """The tool of a command without arguments."""
    def run(app, args):
        printer_id(app.cfg["printers"], args)
        require_support(app, args["printer"], action)
        return command_reply(execute(app, args["printer"], action, {}, args.get("idempotency_key")))
    return run


# --- Direct commands: sent is the outcome ---

def direct_ready(app, name, alias, allowed):
    """Common precondition for direct tools: unlocked, connected, allowed state."""
    assert_unlocked(app, alias)
    raw = read_status(app.links, alias)
    if raw.get("connected") is not True:
        raise ToolError(f"{alias} non connessa: movimento rifiutato")
    if callable(allowed):
        ok = allowed(raw.get("state"))
    else:
        ok = allowed is None or raw.get("state") in allowed
    if not ok:
        raise ToolError(f"{alias} nello stato {raw.get('state')}")
    return raw


def run_direct(app, name, args, action, params=None, allowed=None, send=None, after_sent=None):
    """Send one direct MQTT command with idempotency, replay and token handling.

    `params` is None when the token carries it. `send` returns (sent, detail); it must
    use the link's publish/gcode, which return False when the message did not leave.
    """
    printer_id(app.cfg["printers"], args)
    alias, key = args["printer"], args.get("idempotency_key")
    if not (isinstance(key, str) and 8 <= len(key) <= 128):
        raise ToolError("idempotency_key mancante: stringa di 8-128 caratteri")
    with app.command_lock:
        previous = replay_of(app, key, alias, action, params)
        if previous:
            if previous["outcome"] != "sent":
                raise ToolError(f"{action} su {alias}: {previous['outcome']}, {previous['detail']}")
            return as_text(previous)
        direct_ready(app, name, alias, allowed)
        if params is None:
            params = consume_token(app, args.get("token"), alias, action)
        sent, detail = send(params)
        with app.db:
            save(app, key, alias, action, params, "sent" if sent else "not_sent", detail)
        if not sent:
            raise ToolError("Comando non partito: nessun reinvio automatico, riprova con una chiave nuova")
        if after_sent:
            after_sent(alias)
        return as_text({"printer": alias, "action": action, "outcome": "sent", "detail": detail})
