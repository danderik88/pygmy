"""Pygmy's side of Home Assistant: the mode, what is shared, the snapshot the integration polls, the commands it may send.

`app.ha` (mqtt.HaBridge) holds the topic store; MQTT to a broker is one of its two ways out, `ha_snapshot` the other.
"""
import json
import os
import secrets
import sqlite3
import sys
import urllib.parse

import onboard
from core import commands, settings
from core.lookup import is_bambu, link_of, printer_id, read_status
from core.registry import Registry
from core.schema import as_text
from core.settings import HA_MODES
from errors import ToolError
from ha import mqtt
from ha.text import ha_english
from printer_link import with_sequence
from tools import printers
from tools.accessories import accessories_down, accessories_load
from tools.camera import feed_of, set_light
from tools.filament import tool_ams_dry, tool_read_filament
from tools.options import tool_clear_errors, tool_set_fan, tool_set_print_option, tool_set_print_speed
from tools.print_start import set_plate_pending
from tools.spaghetti import tool_dismiss_spaghetti
from tools.status import pygmy_lists, status_dict

registry = Registry()

HA_MQTT_KEYS = ("ha_mode", "ha_mqtt_host", "ha_mqtt_port", "ha_mqtt_user", "ha_mqtt_password")


# --- What Home Assistant may see ---

def ha_shared(app, alias):
    return settings.ha_shared(app.db, alias)


@registry.tool("set_ha_share", "", control=True, app_only=True)
def tool_set_ha_share(app, args):
    """Share a printer with Home Assistant or keep it out (printer Options)."""
    printer_id(app.cfg["printers"], args)
    on = args.get("on")
    if type(on) is not bool:
        raise ToolError("on deve essere true o false")
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'ha_share', ?)", (args["printer"], "on" if on else "off"))
    if app.ha is not None:
        app.ha.apply_share(args["printer"])
    return as_text({"printer": args["printer"], "ha_share": on})


def ha_status(app, alias):
    """The status for Home Assistant: the app/MCP status plus the queue, Ready to print and request lists."""
    result = status_dict(app, {"printer": alias})
    if app.db is not None:
        result.update(pygmy_lists(app, alias))
    return result


def _ams_map_load(app):
    """serial -> {alias, letter, model} the HA bridge last saw, kept across restarts."""
    try:
        row = app.db.execute("SELECT value FROM settings WHERE printer='*' AND key='ha_ams_map'").fetchone()
        return json.loads(row[0]) if row else {}
    except (AttributeError, sqlite3.Error, ValueError):
        return {}


def _ams_map_save(app, known):
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'ha_ams_map', ?)", (json.dumps(known),))


# --- The mode: off, integration (Home Assistant polls /ha/*) or mqtt (a broker) ---

def ha_mode(app):
    return settings.ha_mode(app.db)


def ha_refusal(app):
    """Why /ha/* is closed in the current mode, or None."""
    mode = ha_mode(app)
    if mode == "mqtt":
        return "Home Assistant is set to MQTT in Pygmy settings"
    if mode == "off":
        return "Home Assistant is off in Pygmy settings"
    return None


def instance_id(app):
    """16 hex chars naming this Pygmy install, kept in settings."""
    if app.db is None:
        if app.instance_id is None:
            app.instance_id = secrets.token_hex(8)
        return app.instance_id
    row = app.db.execute("SELECT value FROM settings WHERE printer='*' AND key='instance_id'").fetchone()
    if row:
        return row[0]
    value = secrets.token_hex(8)
    app.db.execute("INSERT OR IGNORE INTO settings VALUES ('*', 'instance_id', ?)", (value,))
    app.db.commit()
    return app.db.execute("SELECT value FROM settings WHERE printer='*' AND key='instance_id'").fetchone()[0]


def _ha_port(text):
    try:
        port = int(text)
    except (TypeError, ValueError):
        return None
    return port if 0 < port < 65536 else None


def _ha_missing(cfg):
    """Why the broker settings cannot be used, or None."""
    if not cfg["ha_mqtt_host"]:
        return "enter the broker host"
    if _ha_port(cfg["ha_mqtt_port"]) is None:
        return "the port must be a number between 1 and 65535"
    if bool(cfg["ha_mqtt_user"]) != bool(cfg["ha_mqtt_password"]):  # both empty = an anonymous broker
        return "set both the broker user and password, or neither"
    return None


def ha_mqtt_get(app):
    cfg = settings.ha_rows(app.db)
    return {"mode": ha_mode(app), "host": cfg["ha_mqtt_host"], "port": _ha_port(cfg["ha_mqtt_port"]) or 1883,
            "user": cfg["ha_mqtt_user"], "password_set": bool(cfg["ha_mqtt_password"])}


registry.tool("ha_mqtt_get", "", control=True, app_only=True)(lambda app, args: as_text(ha_mqtt_get(app)))


def _announce_for(app, mode):
    """mDNS announce only while the mode is integration; a failure is logged, never raised."""
    try:
        if mode != "integration" or "port" not in app.cfg or not app.db_path:  # no port = not serving (unit tests); no database = no pairing
            app.announcer.stop()
            return
        bind = urllib.parse.urlsplit(app.cfg.get("local_url", "")).hostname or "0.0.0.0"
        why = app.announcer.start(bind, app.cfg["port"], instance_id(app))
    except Exception as err:
        why = f"could not announce on the network: {err}"
    if why:
        print(f"ha: {why}", file=sys.stderr, flush=True)


def on_ha_mode(app, mode, **connect):
    """Make the transports match the mode (mDNS announcer and MQTT). Returns why MQTT is not connected, or None."""
    _announce_for(app, mode)
    if app.ha is None:
        return "the Home Assistant bridge is not running" if mode == "mqtt" else None
    if mode != "mqtt":
        app.ha.disconnect_mqtt(clear=True)
        return None
    cfg = settings.ha_rows(app.db)
    error = _ha_missing(cfg)
    if error:
        app.ha.disconnect_mqtt()  # never keep talking to the previous broker
        return error
    try:
        return app.ha.connect_mqtt(cfg["ha_mqtt_host"], int(cfg["ha_mqtt_port"]), cfg["ha_mqtt_user"], cfg["ha_mqtt_password"], **connect)
    except Exception as err:
        return f"could not start MQTT: {err}"


def ha_mqtt_set(app, args):
    """Save the mode and broker fields and apply the mode live. Returns the settings plus "error" (why MQTT is not connected, or None).
    The fields are always saved, even when the broker cannot be reached: the user sees what he typed and the reason."""
    if "mode" in args and args["mode"] not in HA_MODES:
        return {**ha_mqtt_get(app), "error": "mode must be off, integration or mqtt"}
    cfg = settings.ha_rows(app.db)
    for key, name in (("ha_mqtt_host", "host"), ("ha_mqtt_user", "user")):
        if name in args:
            cfg[key] = str(args[name] or "").strip()
    if "port" in args:
        cfg["ha_mqtt_port"] = str(args["port"] or "1883").strip()
    if args.get("clear_password") is True:
        cfg["ha_mqtt_password"] = ""
    elif args.get("password"):
        cfg["ha_mqtt_password"] = str(args["password"])
    if "mode" in args:
        cfg["ha_mode"] = args["mode"]
    elif cfg["ha_mode"] not in HA_MODES:
        cfg["ha_mode"] = "integration"
    if app.db is not None:
        for key in HA_MQTT_KEYS:
            app.db.execute("INSERT OR REPLACE INTO settings VALUES ('*', ?, ?)", (key, cfg[key]))
        app.db.commit()
    error = on_ha_mode(app, cfg["ha_mode"])
    return {**ha_mqtt_get(app), "error": error}


registry.tool("ha_mqtt_set", "", control=True, app_only=True)(lambda app, args: as_text(ha_mqtt_set(app, args)))


def start_ha(app):
    """Always build the HA bridge (topic store); MQTT only when the mode is mqtt with a usable broker."""
    env = os.environ
    names = settings.parse_pairs(env["PYGMY_HA_NAMES"]) if env.get("PYGMY_HA_NAMES") else {}
    names = {**{alias: entry.get("name") for alias, entry in onboard.load_store(printers.store_path()).items()}, **names}

    def snapshot(alias):
        try:
            return feed_of(app, alias).latest(max_age_s=10.0)
        except Exception:  # (ToolError, camera.CameraError) and the rest: a photo is a bonus
            return None

    cfg = settings.ha_rows(app.db)
    app.ha = mqtt.HaBridge(
        None, 1883, cfg["ha_mqtt_user"], cfg["ha_mqtt_password"], list(app.cfg["printers"]),
        lambda alias: ha_status(app, alias), lambda *command: ha_action(app, *command), names, env.get("PYGMY_HA_LANG", "en"),
        snapshot=snapshot, profile=lambda alias: printers.profile_of(app, alias),
        ams_drying=lambda alias: onboard.ams_drying(printers.model_code(alias)),
        shared=lambda alias: ha_shared(app, alias),
        maker=lambda alias: "Bambu Lab" if is_bambu(app.links, alias) else "Klipper",
        ams_store=(lambda: _ams_map_load(app), lambda known: _ams_map_save(app, known)) if app.db is not None else None,
        accessories=lambda alias: [a for a in accessories_load(app) if a["printer"] == alias])
    app.ha.start()
    why = on_ha_mode(app, ha_mode(app), wait=0)
    if why:
        print(f"ha: MQTT stays off: {why}", file=sys.stderr, flush=True)


# --- What the integration polls: /ha/snapshot, /ha/events, /ha/photo/<alias> ---

def ha_snapshot(app, since):
    """The HA topic store for the integration: everything (since < 0) or what changed after `since`."""
    configs, states = {}, {}
    with app.ha._lock:
        seq = app.ha.seq
        for topic, payload in app.ha.store.items():
            changed = app.ha.changed.get(topic, 0)
            if since >= 0 and changed <= since:
                continue
            if payload is None:
                if since < 0:
                    continue
                value = None
            elif isinstance(payload, bytes):
                value = f"photo:{changed}"  # the JPEG is fetched from /ha/photo/<alias>
            else:
                value = payload
            if topic.endswith("/config"):
                try:
                    configs[topic] = None if value is None else json.loads(value)
                except ValueError:
                    continue
            else:
                states[topic] = value
    live = {}
    for alias in app.cfg["printers"]:
        if not ha_shared(app, alias):
            continue
        try:
            rtsp = json.loads(printers.tool_camera_urls(app, {"printer": alias})[0]["text"])["rtsp"]
        except Exception as err:  # one printer's camera must not sink the whole snapshot
            print(f"ha: no live view for {alias}: {err}", file=sys.stderr, flush=True)
            continue
        if rtsp:
            live[alias] = {"stream_source": rtsp, "name": app.ha.names.get(alias) or alias}
    result = {"epoch": app.ha.epoch, "seq": seq, "instance": instance_id(app), "configs": configs, "states": states, "live": live}
    down = accessories_down(app)
    if down:
        result["accessories"] = down
    return result


def ha_events(app, since):
    """The alerts after `since`, oldest first."""
    with app.ha._lock:
        events = [{"seq": n, "alias": alias, "event_type": e.get("event_type"), "title": e.get("title"),
                   "message": e.get("message")} for n, alias, e in app.ha.events if n > since]
        seq = app.ha.seq
    return {"epoch": app.ha.epoch, "seq": seq, "events": events}


def ha_photo(app, alias):
    """The printer's last-print JPEG, or None."""
    with app.ha._lock:
        photo = app.ha.store.get(f"pygmy/{alias}/photo")
    return photo if isinstance(photo, bytes) else None


# --- What Home Assistant may command ---

def ha_action(app, alias, action, value, key):
    try:
        return _ha_action(app, alias, action, value, key)
    except ToolError as err:
        raise ToolError(ha_english(str(err), action)) from None


def _ha_action(app, alias, action, value, key):
    """The only commands Home Assistant may send (spec 8.6): never a print start."""
    if not ha_shared(app, alias):
        raise ToolError(f"{(app.ha._printer_name(alias) if app.ha else alias)} is not shared with Home Assistant (Pygmy, printer Options)")
    if action == "light":
        return set_light(app, app.cfg["printers"][alias], value)
    if action.startswith("light_"):
        slug = action[len("light_"):]
        light = next((l for l in read_status(app.links, alias).get("lights") or []
                      if mqtt.light_slug(l.get("name")) == slug), None)
        if light is None:
            raise ToolError(f"Unknown light '{slug}'")
        return set_light(app, app.cfg["printers"][alias], value, light["name"])
    if action == "plate_cleared":
        return set_plate_pending(app, alias, False)
    if action in ("pause", "resume", "stop"):
        commands.require_support(app, alias, action)
        if action == "stop":
            app.axes.pop(alias, None)
        return commands.command_reply(commands.execute(app, alias, action, {}, key))
    if action == "speed":
        return tool_set_print_speed(app, {"printer": alias, "level": value, "idempotency_key": key})
    if action in ("fan_part", "fan_aux", "fan_chamber"):
        return tool_set_fan(app, {"printer": alias, "fan": action[4:], "percent": value, "idempotency_key": key})
    if action.startswith("opt_") and action[4:] in ("auto_recovery", "sound_enable",
                                                    "filament_tangle_detect", "pygmy_spaghetti",
                                                    "pygmy_spaghetti_pause", "pygmy_start_photo"):
        return tool_set_print_option(app, {"printer": alias, "option": action[4:], "enabled": value,
                                             "idempotency_key": key})
    if action == "clear_errors":
        return tool_clear_errors(app, {"printer": alias, "idempotency_key": key})
    if action == "dismiss_spaghetti":
        return tool_dismiss_spaghetti(app, {"printer": alias})
    if action.startswith("read_"):
        return tool_read_filament(app, {"printer": alias, "slot": value, "idempotency_key": key})
    if action in ("dry_start", "dry_stop"):
        args = {"printer": alias, "unit": value["letter"], "action": action[4:], "idempotency_key": key}
        args.update({k: value[k] for k in ("temp", "hours") if k in value})
        return tool_ams_dry(app, args)
    if action == "plate_detection":
        payload = {"xcam": {"command": "xcam_control_set", "module_name": "buildplate_marker_detector",
                            "control": bool(value), "print_halt": True}}
        if not link_of(app.links, alias).publish(with_sequence(payload)):
            raise ToolError("Comando non partito")
        return
    raise ToolError(f"Home Assistant may not send the action '{action}'")
