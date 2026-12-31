"""Printer accessories (heater, fan, light, switch, dryer, power relay), driven through the Home Assistant integration."""
import json
import secrets
import sqlite3
import threading
import time

import onboard
from accessory_views import (
    ACC_ACTIONS, DRY_PROFILES, KINDS, _is_number, _left_text, ams_slots_of, dry_profile, dryer_bay_source, dryer_fill,
    dryer_per_bay, dryer_suggest, dryer_text, heater_view,
)
from core.lookup import link_of, printer_id
from core.registry import Registry
from core.schema import as_text
from core.settings import ha_mode
from errors import ToolError

registry = Registry()

DRYER_WAITING = "Waiting for Home Assistant: update the Pygmy integration to 0.2.8 if this stays"
DRYER_PARTS = "Pygmy drives only its heater, timer and start switch"
ACC_NEED_INTEGRATION = "Accessories need the Home Assistant integration: set Home Assistant to Integration in Settings"
ACC_NOT_CONNECTED = "Home Assistant isn't connected: pair it in Settings"
ACC_SEEN_S, ACC_COMMAND_S, ACC_LIST_S = 15, 30, 60  # integration poll freshness, command pickup, picker answer age


class AccessoryLink:
    """In-memory side of the accessories: what the integration last reported and what the app asked it to do."""

    def __init__(self, app, clock=time.time):
        self.app = app  # whose stored accessories the results and errors belong to
        self.clock = clock
        self.lock = threading.RLock()
        self.states = {}      # entity_id -> state dict, or None when Home Assistant no longer has it
        self.entities = {}    # domain -> (time, [{"entity_id", "name"[, "device_id"]}]) for the picker
        self.want = set()     # domains the picker waits for
        self.queue = []       # (time, command) not yet delivered
        self.sent = {}        # command id -> (time, command) delivered, no result yet
        self.errors = {}      # accessory id -> last command refusal
        self.seen = None      # time of the last snapshot poll
        self.unit = "°C"

    def post(self, body):
        """Take one POST /ha/accessories body; raise ValueError saying what is wrong with it."""
        if not isinstance(body, dict):
            raise ValueError("body must be a JSON object")
        states, entities, results = body.get("states") or {}, body.get("entities") or {}, body.get("results") or []
        if not isinstance(states, dict) or not all(v is None or isinstance(v, dict) for v in states.values()):
            raise ValueError("states must map entity ids to objects or null")
        if not isinstance(entities, dict) or not all(
                isinstance(v, list) and all(isinstance(e, dict) and isinstance(e.get("entity_id"), str) for e in v)
                for v in entities.values()):
            raise ValueError("entities must map domains to lists of {entity_id, name}")
        if not isinstance(results, list) or not all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in results):
            raise ValueError("results must be a list of {id, error}")
        with self.lock:
            now = self.clock()
            if isinstance(body.get("unit"), str):
                self.unit = body["unit"]
            self.states.update(states)
            for domain, items in entities.items():
                self.entities[domain] = (now, items)
                self.want.discard(domain)
            by_entity = {a["entity_id"]: a["id"] for a in accessories_load(self.app)}
            for res in results:
                cmd = self.sent.pop(res["id"], (0, {}))[1]
                if res.get("error") and cmd.get("entity_id") in by_entity:
                    self.errors[by_entity[cmd["entity_id"]]] = f"Home Assistant refused: {res['error']}"

    def expire(self):
        """Commands nobody picked up or answered within 30 s become that accessory's error."""
        with self.lock:
            now = self.clock()
            late = [cmd for t, cmd in self.queue if now - t > ACC_COMMAND_S]
            late += [cmd for t, cmd in self.sent.values() if now - t > ACC_COMMAND_S]
            if not late:
                return
            self.queue = [(t, c) for t, c in self.queue if now - t <= ACC_COMMAND_S]
            self.sent = {k: v for k, v in self.sent.items() if now - v[0] <= ACC_COMMAND_S}
            by_entity = {a["entity_id"]: a["id"] for a in accessories_load(self.app)}
            for cmd in late:
                if cmd["entity_id"] in by_entity:
                    self.errors[by_entity[cmd["entity_id"]]] = (
                        f"Home Assistant didn't pick up the command in {ACC_COMMAND_S} s: nothing was resent")


def accessories_load(app):
    try:
        row = app.db.execute("SELECT value FROM settings WHERE printer='*' AND key='accessories'").fetchone()
        items = json.loads(row[0]) if row else []
    except (AttributeError, sqlite3.Error, ValueError):
        return []
    return [a for a in items if isinstance(a, dict)] if isinstance(items, list) else []


def accessories_save(app, items):
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES ('*', 'accessories', ?)", (json.dumps(items),))


def accessories_down(app):
    """The `accessories` key of a snapshot reply: what to watch, what the picker waits for, commands to run; or None."""
    with app.acc.lock:
        app.acc.seen = app.acc.clock()
        app.acc.expire()
        items = accessories_load(app)
        out = {}
        watch = [a["entity_id"] for a in items if not a.get("device_id") and a["kind"] != "dryer"]
        controllers = [{"entity_id": a["entity_id"], "device_id": a["device_id"]}
                       for a in items if a["kind"] == "heater" and a.get("device_id")]
        dryers = [{"entity_id": a["entity_id"], "device_id": a.get("device_id")} for a in items if a["kind"] == "dryer"]
        for key, value in (("watch", watch), ("controllers", controllers), ("dryers", dryers), ("list", sorted(app.acc.want))):
            if value:
                out[key] = value
        if app.acc.queue:
            out["commands"] = [cmd for _t, cmd in app.acc.queue]
            for t, cmd in app.acc.queue:
                app.acc.sent[cmd["id"]] = (app.acc.clock(), cmd)
            app.acc.queue = []
        return out or None


def dryer_bays(app, state):
    """The bays of a dryer state as normalized views (spec `bays` item); suggest and slot are filled by the caller."""
    block = (state or {}).get("dryer")
    out = []
    unit = app.acc.unit
    for raw in (block.get("bays") if isinstance(block, dict) else None) or []:
        if not isinstance(raw, dict) or type(raw.get("bay")) is not int:
            continue
        mode = raw.get("state")
        drying = mode not in (None, "off", "unavailable", "unknown")
        target, humidity, left = raw.get("target"), raw.get("humidity"), raw.get("left_s")
        if mode == "unavailable":
            text = "Unavailable"
        elif drying:
            parts = [f"Drying at {target:g} {unit}" if isinstance(target, (int, float)) else "Drying",
                     _left_text(left), f"{humidity:g} %" if isinstance(humidity, (int, float)) else None]
            text = " · ".join(p for p in parts if p)
        else:
            text = "Off"
        out.append({"bay": raw["bay"], "slot": None, "text": text, "current": raw.get("temp"), "target": target,
                    "min": raw.get("min"), "max": raw.get("max"), "humidity": humidity, "left_s": left, "drying": drying,
                    "has_timer": raw.get("hours_min") is not None and raw.get("hours_max") is not None,
                    "hours_min": raw.get("hours_min"), "hours_max": raw.get("hours_max"), "suggest": None})
    return sorted(out, key=lambda b: b["bay"])


def raw_status_of(app, alias):
    try:
        return link_of(app.links, alias).snapshot()
    except Exception:  # a printer that does not answer: no AMS to suggest from, the card still works
        return {}


def accessory_link_reason(app):
    """Why accessories cannot talk to Home Assistant right now (mode, or no integration poll for 15 s), or None."""
    if ha_mode(app.db) != "integration":
        return ACC_NEED_INTEGRATION
    with app.acc.lock:
        if app.acc.seen is None or app.acc.clock() - app.acc.seen > ACC_SEEN_S:
            return ACC_NOT_CONNECTED
    return None


def accessory_reason(app, acc):
    """Why this accessory cannot be used right now, or None."""
    down = accessory_link_reason(app)
    if down:
        return down
    with app.acc.lock:
        if acc["entity_id"] in app.acc.states:
            state = app.acc.states[acc["entity_id"]]
            if state is None:
                return f"{acc['name']} is no longer in Home Assistant"
            if state.get("state") == "unavailable":
                return f"{acc['name']} is unavailable in Home Assistant"
            elif acc["kind"] == "dryer" and not isinstance(state.get("dryer"), dict):
                return DRYER_WAITING
        else:
            return DRYER_WAITING if acc["kind"] == "dryer" else \
                "Waiting for Home Assistant: update the Pygmy integration to 0.2.6 if this stays"
    return None


def accessory_view(app, acc, raw=None):
    app.acc.expire()
    with app.acc.lock:
        state = app.acc.states.get(acc["entity_id"])
        error = app.acc.errors.get(acc["id"])
        unit = app.acc.unit
    attrs = (state or {}).get("attributes") or {}
    view = {"id": acc["id"], "kind": acc["kind"], "name": acc["name"], "entity_id": acc["entity_id"],
            "state": (state or {}).get("state"), "text": "", "current": None, "target": None, "min": None, "max": None,
            "presets": [], "speed": None, "can_speed": False, "reason": accessory_reason(app, acc), "error": error}
    if acc["kind"] == "dryer":
        bays = dryer_bays(app, state)
        if bays:
            dryer_fill(acc, bays, raw if raw is not None else raw_status_of(app, acc["printer"]))
        view.update({"ams": acc.get("ams"), "per_bay": dryer_per_bay(bays), "bays": bays})
        if bays and not (state or {}).get("state") == "unavailable":
            view["text"] = dryer_text(bays)
    if not state:
        return view
    if state.get("state") == "unavailable":
        view["text"] = "Unavailable"
    elif acc["kind"] == "dryer":
        pass
    elif acc["kind"] == "heater":
        heater = heater_view(state)
        view.update({k: heater[k] for k in ("current", "target", "min", "max", "presets")})
        if heater["heating"]:
            view["text"] = f"Heating to {heater['target']:g} {unit}" if heater["target"] is not None else "On"
        else:
            view["text"] = "Off"
    else:
        view["text"] = "On" if state.get("state") == "on" else "Off"
        if acc["kind"] == "fan":
            view["speed"] = attrs.get("percentage")
            view["can_speed"] = bool((attrs.get("supported_features") or 0) & 1)
    return view


def _acc_find(app, acc_id):
    for acc in accessories_load(app):
        if acc["id"] == acc_id:
            return acc
    raise ToolError("No such accessory")


def dryer_devices(app):
    """device_id -> accessory name of every stored filament dryer that has a device."""
    return {a["device_id"]: a["name"] for a in accessories_load(app) if a.get("kind") == "dryer" and a.get("device_id")}


def ams_link_check(app, printer, ams, own_id=None):
    """The AMS unit letter a dryer of this printer may feed (None = unlinked); ToolError saying why not."""
    if ams in (None, ""):
        return None
    if not isinstance(ams, str):
        raise ToolError("ams must be an AMS unit like A, or null")
    letter = ams.strip().upper()
    raw = link_of(app.links, printer).snapshot()
    if letter not in [u["unit"] for u in onboard.ams_units(raw.get("ams"), None, raw.get("ams_exist_bits"))]:
        raise ToolError(f"This printer has no AMS {letter}")
    for other in accessories_load(app):
        if other["kind"] == "dryer" and other["printer"] == printer and other.get("ams") == letter and other["id"] != own_id:
            raise ToolError(f"AMS {letter} is already fed by {other['name']}")
    return letter


@registry.tool("accessory_link", "", {"required": []}, control=True, app_only=True)
def tool_accessory_link(app, args):
    """Change which AMS unit a filament dryer feeds (null = none)."""
    acc = _acc_find(app, args.get("id"))
    if acc["kind"] != "dryer":
        raise ToolError(f"{acc['name']} is not a filament dryer")
    letter = ams_link_check(app, acc["printer"], args.get("ams"), acc["id"])
    acc = {**acc, "ams": letter}
    accessories_save(app, [acc if a["id"] == acc["id"] else a for a in accessories_load(app)])
    return as_text(accessory_view(app, acc))


@registry.tool("accessory_entities", "", {"required": []}, control=True, app_only=True)
def tool_accessory_entities(app, args):
    """The Home Assistant entities a picker can offer for a kind; {"waiting": true} until the integration answers."""
    kind = args.get("kind")
    if kind not in KINDS:
        raise ToolError("kind must be one of: " + ", ".join(KINDS))
    down = accessory_link_reason(app)
    if down:
        raise ToolError(down)
    domains = KINDS[kind]
    with app.acc.lock:
        now = app.acc.clock()
        stale = [d for d in domains if d not in app.acc.entities or now - app.acc.entities[d][0] > ACC_LIST_S]
        if stale:
            app.acc.want.update(stale)
            return as_text({"waiting": True})
        found = [e for d in domains for e in app.acc.entities[d][1]]
    if kind == "dryer":
        found = [{k: v for k, v in e.items() if k != "members"} for e in found]
    else:  # the parts of a dryer device are never offered as a fan, switch, light or heater
        found = [e for e in found if not e.get("device_id") or e["device_id"] not in dryer_devices(app)]
    if not found:
        raise ToolError("Home Assistant has no climate entities to use as a filament dryer (climate.*)" if kind == "dryer"
                        else f"Home Assistant has no {kind} entities ({', '.join(d + '.*' for d in domains if d != 'controller')})")
    return as_text({"entities": found})


@registry.tool("accessory_add", "", {"required": []}, control=True, app_only=True)
def tool_accessory_add(app, args):
    kind, entity = args.get("kind"), args.get("entity_id")
    if kind not in KINDS:
        raise ToolError("kind must be one of: " + ", ".join(KINDS))
    if not isinstance(entity, str) or "." not in entity:
        raise ToolError("entity_id must be a Home Assistant entity id like fan.lab")
    if args.get("room") is True:
        owner = "room"
        if kind == "heater":
            raise ToolError("A chamber heater belongs to one printer, not the room: add it from that printer's Options")
        if kind == "dryer":
            raise ToolError("A filament dryer belongs to one printer, not the room: add it from that printer's Options")
        if kind == "power":
            raise ToolError("A printer's power relay belongs to one printer, not the room: add it from that printer's Options")
    else:
        printer_id(app.cfg["printers"], args)
        owner = args["printer"]
    if kind == "power" and any(a["kind"] == "power" and a["printer"] == owner for a in accessories_load(app)):
        raise ToolError(f"{owner} already has a power relay: remove it first")
    domain, device_id, name, members, listed = entity.split(".")[0], None, None, [], False
    held = dryer_devices(app)
    for stored in accessories_load(app):
        if kind != "dryer" and stored["kind"] == "dryer" and entity in (stored.get("members") or []):
            raise ToolError(f"{entity} belongs to the filament dryer {stored['name']}: {DRYER_PARTS}")
    with app.acc.lock:
        for dom, (_t, found) in app.acc.entities.items():
            for item in found:
                if item.get("entity_id") != entity:
                    continue
                if kind != "dryer" and item.get("device_id") in held:
                    raise ToolError(f"{entity} belongs to the filament dryer {held[item['device_id']]}: {DRYER_PARTS}")
                if dom in KINDS[kind]:
                    listed = True
                    name = item.get("name")
                    device_id = item.get("device_id") if dom in ("controller", "dryer") else None
                    members = item.get("members") or [] if dom == "dryer" else []
                    if dom == "controller" and not device_id:
                        raise ToolError(f"{entity} has no device in Home Assistant")
    if kind == "dryer":
        if domain != "climate":
            raise ToolError(f"{entity} is not a climate entity: pick the filament dryer from the list")
        if not listed:
            raise ToolError(f"{entity} is not in Home Assistant's filament dryer list: pick the dryer from the list")
    elif domain not in KINDS[kind] and not device_id:
        raise ToolError(f"{entity} is not a {'/'.join(d for d in KINDS[kind] if d != 'controller')} entity"
                        + (": pick the controller device from the list" if kind == "heater" else ""))
    items = accessories_load(app)
    for item in items:
        if item["entity_id"] == entity:
            raise ToolError(f"{entity} is already an accessory of {item['printer']}")
        if kind == "dryer" and item["entity_id"] in members:
            raise ToolError(f"{item['entity_id']} on this device is already the accessory {item['name']} "
                            f"of {item['printer']}: remove it first")
    given = args.get("name")
    name = given.strip() if isinstance(given, str) and given.strip() else (name or entity)
    acc = {"id": secrets.token_hex(3), "printer": owner, "kind": kind, "entity_id": entity, "device_id": device_id, "name": name}
    if kind == "dryer":
        acc["ams"] = ams_link_check(app, owner, args.get("ams"))
        acc["members"] = [m for m in members if isinstance(m, str)]
    accessories_save(app, items + [acc])
    if owner != "room" and app.ha is not None:
        app.ha.refresh_discovery(owner)
    return as_text(accessory_view(app, acc))


@registry.tool("accessory_rename", "", {"required": []}, control=True, app_only=True)
def tool_accessory_rename(app, args):
    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ToolError("name must not be empty")
    acc = _acc_find(app, args.get("id"))
    accessories_save(app, [{**a, "name": name.strip()} if a["id"] == acc["id"] else a for a in accessories_load(app)])
    if acc["printer"] != "room" and app.ha is not None:
        app.ha.refresh_discovery(acc["printer"])
    return as_text({"ok": True})


@registry.tool("accessory_remove", "", {"required": []}, control=True, app_only=True)
def tool_accessory_remove(app, args):
    acc = _acc_find(app, args.get("id"))
    accessories_save(app, [a for a in accessories_load(app) if a["id"] != acc["id"]])
    with app.acc.lock:
        app.acc.states.pop(acc["entity_id"], None)
        app.acc.errors.pop(acc["id"], None)
    if acc["printer"] != "room" and app.ha is not None:
        app.ha.drop_accessory(acc["printer"], acc["id"])
    return as_text({"ok": True})


def dryer_command_value(app, acc, action, value):
    """The checked {temp, hours?, bay?, rh?} for a dryer dry/off; ToolError saying why not."""
    name = acc["name"]
    with app.acc.lock:
        state = app.acc.states.get(acc["entity_id"])
    bays = dryer_bays(app, state)
    if not bays:
        raise ToolError(accessory_reason(app, acc) or DRYER_WAITING)
    value = {} if value is None else value
    if not isinstance(value, dict):
        raise ToolError(f"{action} needs a value like {{\"temp\": 55, \"hours\": 6}}")
    per_bay = dryer_per_bay(bays)
    if per_bay and "bay" not in value:
        raise ToolError(f"{name} has bays {bays[0]['bay']}–{bays[-1]['bay']}: say which one")
    number = value.get("bay", 1)
    first, last = bays[0]["bay"], bays[-1]["bay"]
    bay = next((b for b in bays if b["bay"] == number and type(number) is int), None)
    if bay is None:
        raise ToolError(f"{name} has bays {first}–{last}" if per_bay else f"{name} has one bay")
    where = f"{name} bay {number}" if per_bay else name
    out = {"bay": number} if per_bay else {}
    if action == "off":
        return out
    temp, hours, rh = value.get("temp"), value.get("hours"), value.get("rh")
    if temp is None:  # one tap: the suggestion for what the bay feeds
        if not acc.get("ams"):
            raise ToolError(f"{name} feeds no AMS: set the temperature and hours")
        slots = ams_slots_of(link_of(app.links, acc["printer"]).snapshot(), acc["ams"])
        if slots is None:
            raise ToolError(f"This printer has no AMS {acc['ams']}")
        if per_bay and not 0 < number <= len(slots):
            raise ToolError(f"AMS {acc['ams']} has no slot {number}")
        mats, _slot, text = dryer_bay_source(slots, number, per_bay, acc["ams"])
        if not mats:
            raise ToolError(f"{text} is empty: nothing to dry")
        found = dryer_suggest(mats, bay["min"], bay["max"], text)
        if found is None:
            raise ToolError(f"No drying profile for {next(m for m in mats if dry_profile(m) is None)}: "
                            "set the temperature and hours")
        temp = found["temp"]
        hours = found["hours"] if hours is None and bay["has_timer"] else hours
        rh = found["rh"] if rh is None else rh
    low, high = bay["min"], bay["max"]
    cap = max(p[1] for p in DRY_PROFILES)
    if not _is_number(temp) or temp != temp or temp in (float("inf"), float("-inf")):
        raise ToolError(f"{where} needs a temperature in {app.acc.unit}")
    if (low is not None and temp < low) or (high is not None and temp > high):
        raise ToolError(f"{where} takes {low:g}–{high:g} {app.acc.unit}" if None not in (low, high)
                        else f"{where} cannot dry at {temp:g} {app.acc.unit}")
    if high is None and temp > cap:
        raise ToolError(f"{where} takes up to {cap} {app.acc.unit}")
    out["temp"] = temp
    if hours is not None:
        if not bay["has_timer"]:
            raise ToolError(f"{name} has no timer in Home Assistant: it dries until you press Stop")
        if not _is_number(hours) or not bay["hours_min"] <= hours <= bay["hours_max"]:
            raise ToolError(f"{where}'s timer takes {bay['hours_min']:g}–{bay['hours_max']:g} h")
        out["hours"] = hours
    if rh is not None:
        if type(rh) is not int or not 0 <= rh <= 100:
            raise ToolError(f"{where}'s target humidity takes 0–100 %")
        out["rh"] = rh
    return out


@registry.tool("accessory_command", "", {"required": []}, control=True, app_only=True)
def tool_accessory_command(app, args):
    acc = _acc_find(app, args.get("id"))
    action, value = args.get("action"), args.get("value")
    down = accessory_link_reason(app)
    if down:
        raise ToolError(down)
    if action not in ACC_ACTIONS[acc["kind"]]:
        raise ToolError(f"{acc['name']} takes: {', '.join(ACC_ACTIONS[acc['kind']])}")
    if acc["kind"] == "dryer":
        value = dryer_command_value(app, acc, action, value)
    if action in ("heat", "speed"):
        if type(value) not in (int, float):
            raise ToolError(f"{action} needs a number")
    if action == "heat":
        with app.acc.lock:
            view = heater_view(app.acc.states.get(acc["entity_id"]))
        low, high = view["min"], view["max"]
        if (low is not None and value < low) or (high is not None and value > high):
            raise ToolError(f"{acc['name']} takes {low:g}–{high:g} {app.acc.unit}" if None not in (low, high)
                            else f"{acc['name']} cannot heat to {value:g} {app.acc.unit}")
    if action == "speed" and not 0 <= value <= 100:
        raise ToolError(f"{acc['name']} takes a speed of 0–100")
    if action == "preset":
        if not acc.get("device_id"):
            raise ToolError(f"{acc['name']} has no presets")
        with app.acc.lock:
            names = heater_view(app.acc.states.get(acc["entity_id"]))["presets"]
        if value not in names:
            raise ToolError(f"{acc['name']} has no preset {value}: " + ", ".join(map(str, names)))
    cmd = {"id": secrets.token_hex(3), "entity_id": acc["entity_id"], "action": action}
    if action in ("heat", "speed", "preset") or acc["kind"] == "dryer":
        cmd["value"] = value
    with app.acc.lock:
        app.acc.errors.pop(acc["id"], None)
        app.acc.queue.append((app.acc.clock(), cmd))
    return as_text({"ok": True, "id": cmd["id"]})


def accessories_status(app, alias, raw=None):
    """This printer's accessories and the room devices, for status."""
    items = accessories_load(app)
    return ([accessory_view(app, a, raw) for a in items if a["printer"] == alias],
            [accessory_view(app, a) for a in items if a["printer"] == "room"])


def accessories_forget(app, alias):
    """Drop every accessory of a printer that is being removed."""
    gone = [a for a in accessories_load(app) if a["printer"] == alias]
    if gone:
        accessories_save(app, [a for a in accessories_load(app) if a["printer"] != alias])
        with app.acc.lock:
            for a in gone:
                app.acc.states.pop(a["entity_id"], None)
                app.acc.errors.pop(a["id"], None)
