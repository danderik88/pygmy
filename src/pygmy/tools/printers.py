"""The printers added from the app: the store (printers.json), their live links, and the tools that find, add and remove them.

Access codes and API keys enter here and go into the store and the link; no tool result and no log line may hold them.
"""
import json
import os
import sys
import threading
import time
import urllib.parse
from pathlib import Path

import camera
import go2rtc
import onboard
from core.lookup import printer_id, read_status
from core.registry import Registry
from core.schema import as_text
from errors import ToolError
from moonraker_link import MoonrakerLink
from motion import ENVELOPES, MODEL_ENVELOPE
from printer_link import PrinterLink, check_fingerprint
from tools.accessories import accessories_forget

registry = Registry()

REASONS = {"unreachable": "Printer unreachable: check the IP", "not a Bambu printer": "This device does not answer like a supported printer",
           "wrong access code": "Wrong access code: check it on the printer screen", "no report": "The printer answered but sent no data: check LAN-only and Developer Mode",
           "moonraker unreachable": "Moonraker does not answer at that IP and port",
           "moonraker key": "Moonraker asks for an API key: enter it under Advanced",
           "not moonraker": "Something answers at that IP and port, but it is not Moonraker"}


# --- The store: printers.json in the state folder, and what it says about a printer ---

def store_path():
    return Path(os.environ["STATE_DIRECTORY"]) / "printers.json"


def fingerprint_dir():
    d = Path(os.environ["STATE_DIRECTORY"]) / "fingerprints"
    d.mkdir(exist_ok=True)
    return d


def app_added(alias):
    store = onboard.load_store(store_path())
    if alias not in store:
        raise ToolError("solo le stampanti aggiunte dall'app si gestiscono da qui")
    return store


def model_code(alias):
    """Model code of an app-added printer; "" when the store is not there (tests, nothing app-added)."""
    try:
        return (onboard.load_store(store_path()).get(alias) or {}).get("model", "")
    except KeyError:  # no STATE_DIRECTORY
        return ""


def model_from_cfg(model):
    return bool(onboard.MODELS.get(model, {}).get("from_cfg"))


def envelope_name_of(app, alias):
    """The measured envelope name of this printer's model, or None (then no motion at all)."""
    added = onboard.load_store(store_path()).get(alias) if os.environ.get("STATE_DIRECTORY") else None
    if added is None:  # not a printer added in the app: motion locked
        return None
    if isinstance(app.links.get(alias), MoonrakerLink):  # Klipper: the limits come from the printer, per printer
        return "KLIPPER"
    return MODEL_ENVELOPE.get(added.get("model"))


def envelope_of(app, alias):
    name = envelope_name_of(app, alias)
    if name == "KLIPPER":
        axes = read_status(app.links, alias).get("axes")
        if not axes or len(axes.get("min") or []) < 3 or len(axes.get("max") or []) < 3:
            raise ToolError(f"{alias}: limiti assi non letti dalla stampante")
        (x0, y0, z0), (x1, y1, z1) = axes["min"], axes["max"]
        # The bed is always under the nozzle, so Z never goes negative even when Klipper's min does.
        return {"x": (x0, x1), "y": (y0, y1), "z": (max(0, z0), z1), "safe": None, "keep_out": None,
                "first": {"x": (x0 + x1) / 2, "y": (y0 + y1) / 2, "z": 10}}
    return ENVELOPES[name] if name else None


def tested_model(app, alias):
    """Whether the user tested this model by hand: Expert mode stays locked on anything else."""
    code = model_code(alias)
    # Klipper refuses unhomed and out-of-range moves itself, from printer.cfg: nothing to map by hand.
    if code in onboard.TESTED_MODELS or envelope_name_of(app, alias) == "KLIPPER":
        return True
    # PYGMY_EXPERT_MODELS lets a tester unlock Expert mode on a model whose safe area is being mapped.
    expert = os.environ.get("PYGMY_EXPERT_MODELS") or ""
    return code in {entry.strip() for entry in expert.split(",") if entry.strip()}


def app_names_models(app):
    """Display names and models of the printers added from the app (no access codes)."""
    try:
        store = onboard.load_store(store_path())
    except KeyError:  # no STATE_DIRECTORY
        return {}, {}
    return ({alias: e["name"] for alias, e in store.items()},
            {alias: e.get("label") or onboard.model_name(e["model"], e.get("enclosure"), profile_of(app, alias))
             for alias, e in store.items()})


# --- What a printer showed while printing ---

def profile_of(app, alias):
    if app.db is None:
        return None
    row = app.db.execute("SELECT value FROM settings WHERE printer=? AND key='profile'", (alias,)).fetchone()
    if row is None:
        return None
    profile = json.loads(row[0])
    profile.setdefault("chamber_sensor", onboard.chamber_sensor(model_code(alias)))
    return profile


def learn_profile(app, alias, snap, raw):
    """Only a print shows what the printer really has (the chamber fan of a P1S runs only then)."""
    if app.db is None or str(snap.get("state")).upper() not in ("RUNNING", "PAUSE"):
        return
    profile = onboard.learn(profile_of(app, alias), snap, raw)
    with app.db:
        app.db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'profile', ?)", (alias, json.dumps(profile)))


def watch_profiles(app):
    while True:
        for alias in list(app.links):
            try:
                learn_profile(app, alias, app.links[alias].snapshot(), app.links[alias].raw)
            except Exception as err:
                print(f"{alias}: profile: {err}", file=sys.stderr)
        time.sleep(10)


# --- Camera streams in go2rtc ---

def pygmy_base(app):
    """Pygmy's own HTTP address as seen from go2rtc on this host: the loopback /stream/ listener."""
    return f"http://127.0.0.1:{app.cfg.get('loopback_port', 8767)}"


def cam_orientation(app, alias):
    """EXIF Orientation of a Klipper webcam (Moonraker's flip/rotation); 1 for every other printer."""
    link = app.links.get(alias)
    if not isinstance(link, MoonrakerLink):
        return 1
    try:
        link.snapshot_url()  # reads the webcam list, flips included
    except (OSError, ValueError):
        pass
    return camera.exif_orientation(*link.cam_flip)


def register_stream(app, alias, entry):
    """Tell go2rtc about the printer in the background: Pygmy starts at once even when go2rtc is down."""
    src = go2rtc.source_for(alias, entry, pygmy_base(app), app.cfg.get("stream_token"), cam_orientation(app, alias))
    if src is None:  # jpeg printers need PYGMY_STREAM_TOKEN: nothing to register without it
        return
    threading.Thread(target=go2rtc.add_stream, args=(alias, src), daemon=True).start()


def keep_streams(app):
    """Re-register every stream each minute: go2rtc keeps them in memory and may have restarted."""
    while True:
        try:
            for alias, entry in onboard.load_store(store_path()).items():
                src = go2rtc.source_for(alias, entry, pygmy_base(app), app.cfg.get("stream_token"), cam_orientation(app, alias))
                if src is not None:
                    go2rtc.add_stream(alias, src)
        except Exception as err:  # never the sources: they hold the access codes
            print(f"go2rtc: streams: {type(err).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def request_host(app):
    """The Host header without its port, or None outside a request."""
    host = getattr(app.request, "host", "")
    return host.split(":")[0] or None


@registry.tool("camera_urls", "", control=True, app_only=True)
def tool_camera_urls(app, args):
    """Where this printer's camera can be watched from: RTSP for Home Assistant."""
    alias = args["printer"]
    printer_id(app.cfg["printers"], args)
    host = os.environ.get("PYGMY_PUBLIC_HOST") or request_host(app)
    user, password = os.environ.get("PYGMY_RTSP_USER"), os.environ.get("PYGMY_RTSP_PASS")
    rtsp = None
    if user and password and host:  # no credentials or no host: nothing a client could open
        rtsp = (f"rtsp://{urllib.parse.quote(user, safe='')}:{urllib.parse.quote(password, safe='')}"
                f"@{host}:8554/{alias}")
    return as_text({"rtsp": rtsp, "kind": onboard.camera_kind(model_code(alias))})


# --- The live link of each printer ---

def add_link(app, alias, entry, der=None):
    if onboard.is_klipper(entry.get("model")):  # Moonraker over HTTP: no certificate, no MQTT, no AMS.
        app.links[alias] = MoonrakerLink(alias, entry["host"], entry.get("api_key", ""), int(entry.get("port", 7125)),
                                         light=entry.get("light"))
        app.cfg.setdefault("printers", {}).setdefault(alias, f"app:{alias}")
        app.links[alias].start()
        if app.ha is not None:
            app.ha.add_alias(alias, entry.get("name"))
        return
    if der is not None:  # Pin the certificate the probe just checked.
        check_fingerprint(str(fingerprint_dir()), alias, der)
    app.links[alias] = PrinterLink(alias, entry["host"], entry["serial"], entry["access_code"], str(fingerprint_dir()),
                                   ams_drying=onboard.ams_drying(entry.get("model") or ""))
    app.cfg.setdefault("printers", {}).setdefault(alias, f"app:{alias}")  # unique: photo and light look the printer up by it
    app.links[alias].start()
    register_stream(app, alias, entry)
    if app.ha is not None:
        app.ha.add_alias(alias, entry.get("name"))


def drop_link(app, alias):
    link = app.links.pop(alias, None)
    with app.pf_lock:
        app.printer_files.pop(alias, None)
    if link is not None:
        link.stop()
    app.feeds.pop(alias, None)
    app.watches.pop(alias, None)


def start_links(app):
    """One link per printer in the app store (the only source of printers)."""
    for alias, entry in onboard.load_store(store_path()).items():
        if alias not in app.links:
            add_link(app, alias, entry)


# --- Tools: find, add, change and remove a printer ---

@registry.tool("list_printers",
               "Elenco delle stampanti gestite da Pygmy: alias, nome e modello. Nessun access code.",
               {"type": "object", "properties": {}, "required": []})
def tool_list_printers(app, _args):
    """The printers Pygmy manages, for the app's picker: aliases, display names, models. No access codes."""
    names, models = app_names_models(app)
    try:
        store = onboard.load_store(store_path())
    except KeyError:  # no STATE_DIRECTORY
        store = {}
    custom = sorted(a for a, e in store.items() if model_from_cfg(e.get("model")))
    klipper = sorted(a for a, e in store.items() if onboard.is_klipper(e.get("model")))
    return as_text({"printers": sorted(app.cfg["printers"]), "names": names, "models": models, "custom": custom,
                    "klipper": klipper, "public_url": app.cfg.get("public_url", "")})


@registry.tool("discover_printers", "", control=True, app_only=True)
def tool_discover_printers(app, args):
    managed = {link.serial for link in app.links.values()}
    rows = [{**p, "brand": "Bambu Lab", "model_name": onboard.model_name(p["model"]), "supported": onboard.supported(p["model"]),
             "managed": p["serial"] in managed} for p in onboard.heard()]
    hosts = {(getattr(link, "host", None), getattr(link, "port", None)) for link in app.links.values()}
    prefixes = onboard.lan_prefixes([p["ip"] for p in rows] + [h for h, _ in hosts])
    klippers = onboard.klipper_heard(prefixes, force=True) if args.get("scan") else onboard.klipper_cached()
    for k in klippers:
        rows.append({**k, "kind": "klipper", "serial": f"{k['ip']}:{k['port']}", "supported": True,
                     "model_name": onboard.model_name(k["model"]) if k["model"] else "Klipper printer",
                     "managed": (k["ip"], k["port"]) in hosts})
    return as_text({"printers": rows, "klipper_models": onboard.klipper_models()})


@registry.tool("identify_printer", "", control=True, app_only=True)
def tool_identify_printer(app, args):
    """What answers at a typed IP: Moonraker (Klipper) or else a printer that wants an access code."""
    host = (args.get("ip") or "").strip()
    if not host:
        raise ToolError("Enter the printer IP")
    for port in onboard.SCAN_PORTS:
        try:
            info = onboard.moonraker_get(host, port, "/printer/info", timeout=3)
        except onboard.ProbeError as err:
            if err.reason != "moonraker key":
                continue
            info = {"state": "?"}  # Moonraker's own refusal: it wants a key
        if "state" in info:
            name = info.get("hostname", "")
            model = onboard.guess_klipper_model(name)
            return as_text({"kind": "klipper", "ip": host, "port": port, "name": name, "model": model,
                            "model_name": onboard.model_name(model) if model else "Klipper printer"})
    return as_text({"kind": "bambu", "ip": host, "name": "", "model_name": "Bambu Lab printer"})  # nominative use only


def keep_scanning_klipper(app):
    """Moonraker announces nothing by default: look at the LAN each minute so the app lists Klipper printers at once."""
    while True:
        try:
            ips = [p["ip"] for p in onboard.heard()] + [getattr(link, "host", None) for link in app.links.values()]
            onboard.klipper_heard(onboard.lan_prefixes([ip for ip in ips if ip]), force=True)
        except Exception as err:
            print(f"klipper scan: {type(err).__name__}", file=sys.stderr, flush=True)
        time.sleep(60)


def checked(host, code):
    try:
        return onboard.probe(host, code)
    except onboard.ProbeError as err:
        raise ToolError(REASONS.get(err.reason, err.reason)) from None


def add_klipper(app, args, alias):
    host = (args.get("ip") or "").strip()
    if not host:
        raise ToolError("Enter the printer IP")
    model = args.get("model") or ""
    if not onboard.is_klipper(model):
        raise ToolError("Pick the printer model")
    try:
        port = int(args.get("port") or onboard.MOONRAKER_PORT)
    except (TypeError, ValueError):
        port = 0
    if not 0 < port < 65536:
        raise ToolError("The Moonraker port is a number up to 65535")
    api_key = (args.get("api_key") or "").strip()
    store = onboard.load_store(store_path())
    if any(e.get("host") == host and int(e.get("port") or onboard.MOONRAKER_PORT) == port for e in store.values()) \
            or any(getattr(link, "host", None) == host and getattr(link, "port", None) == port for link in app.links.values()):
        raise ToolError("This printer is already added")
    try:
        probed = onboard.probe_moonraker(host, port, api_key)
    except onboard.ProbeError as err:
        raise ToolError(REASONS.get(err.reason, err.reason)) from None
    entry = {"host": host, "port": port, "api_key": api_key, "name": args.get("name").strip(), "model": model}
    if model_from_cfg(model) and (set(probed["limits"]) != {"nozzle_max_c", "bed_max_c"} or not probed["machine"]):
        raise ToolError("Klipper is not ready, so its printer.cfg could not be read: try again with the printer on")
    if probed["limits"]:
        entry["limits"] = probed["limits"]
    if model_from_cfg(model):
        entry["machine"] = probed["machine"]
        if (label := (args.get("label") or "").strip()[:60]):
            entry["label"] = label
    store[alias] = entry
    onboard.save_store(store_path(), store)
    add_link(app, alias, entry)
    print(f"{alias}: Klipper aggiunta dall'app", file=sys.stderr)
    return as_text({"printer": alias, "model_name": entry.get("label") or onboard.model_name(model)})


@registry.tool("add_printer", "", control=True, app_only=True)
def tool_add_printer(app, args):
    try:
        code = None if args.get("kind") == "klipper" else onboard.clean_code(args.get("access_code"))
        alias = onboard.slug(args.get("name"))
    except ValueError as err:
        raise ToolError(str(err)) from None
    with app.add_lock:
        if alias in app.links or alias in app.cfg.get("printers", {}):
            raise ToolError(f"The name {args.get('name') or alias} is already used")
        if args.get("kind") == "klipper":
            return add_klipper(app, args, alias)
        heard = {p["serial"]: p for p in onboard.heard()}
        by_ip = {p["ip"]: p for p in heard.values()}
        seen = heard.get(args.get("serial")) or by_ip.get(args.get("ip"))
        host = args.get("ip") or (seen or {}).get("ip")
        if not host:
            raise ToolError("Printer not found on the network: enter its IP")
        if seen and not onboard.supported(seen["model"]):
            raise ToolError(f"{onboard.model_name(seen['model'])} is not supported yet")
        if (seen or {}).get("serial") in {link.serial for link in app.links.values()}:
            raise ToolError("This printer is already added")
        probed = checked(host, code)
        if probed["serial"] in {link.serial for link in app.links.values()}:
            raise ToolError("This printer is already added")
        seen = heard.get(probed["serial"]) or seen or {}
        entry = {"host": host, "serial": probed["serial"], "access_code": code, "name": args.get("name").strip(),
                 "model": seen.get("model") or onboard.model_from_serial(probed["serial"]),
                 "enclosure": bool(args.get("enclosure"))}
        store = onboard.load_store(store_path())
        store[alias] = entry
        onboard.save_store(store_path(), store)
        add_link(app, alias, entry, probed["der"])
    print(f"{alias}: aggiunta dall'app", file=sys.stderr)
    return as_text({"printer": alias, "model_name": onboard.model_name(entry["model"], entry["enclosure"])})


@registry.tool("set_access_code", "", control=True, app_only=True)
def tool_set_access_code(app, args):
    alias = args["printer"]
    try:
        code = onboard.clean_code(args.get("access_code"))
    except ValueError as err:
        raise ToolError(str(err)) from None
    with app.add_lock:
        store = app_added(alias)
        entry = store[alias]
        if onboard.is_klipper(entry.get("model")):
            raise ToolError("Klipper printers have no access code")
        if checked(entry["host"], code)["serial"] != entry["serial"]:
            raise ToolError("a quell'IP ora risponde un'altra stampante")
        entry["access_code"] = code
        onboard.save_store(store_path(), store)
        drop_link(app, alias)
        add_link(app, alias, entry)
    return as_text({"ok": True})


@registry.tool("rename_printer", "", control=True, app_only=True)
def tool_rename_printer(app, args):
    """New display name; for an Other Klipper printer also what it is (label). The alias stays."""
    alias, name = args["printer"], (args.get("name") or "").strip()
    if not name or len(name) > 40:
        raise ToolError("The name is 1 to 40 characters")
    with app.add_lock:
        store = app_added(alias)
        entry = store[alias]
        entry["name"] = name
        if model_from_cfg(entry.get("model")) and "label" in args:
            label = (args.get("label") or "").strip()[:60]
            entry.pop("label", None) if not label else entry.update(label=label)
        onboard.save_store(store_path(), store)
    if app.ha is not None:
        app.ha.add_alias(alias, name)
    return as_text({"ok": True})


@registry.tool("remove_printer", "", control=True, app_only=True)
def tool_remove_printer(app, args):
    alias = args["printer"]
    with app.add_lock:
        store = app_added(alias)
        del store[alias]
        onboard.save_store(store_path(), store)
        drop_link(app, alias)
        go2rtc.remove_stream(alias)
        app.cfg.get("printers", {}).pop(alias, None)
        if app.ha is not None:  # before the accessories go, so their sensors are cleared too
            app.ha.remove_alias(alias)
        accessories_forget(app, alias)
        for f in fingerprint_dir().glob(f"{alias}*"):
            if f.name in (alias, f"{alias}-cam", f"{alias}-ftp"):
                f.unlink()
    print(f"{alias}: tolta dall'app", file=sys.stderr)
    return as_text({"ok": True})


@registry.tool("set_expert", "", control=True, app_only=True)
def tool_set_expert(app, args):
    """Expert mode is opt-in per device: refused while the model has not been tested by hand."""
    printer_id(app.cfg["printers"], args)
    enabled = args.get("enabled") is True
    if enabled and not tested_model(app, args["printer"]):
        raise ToolError("Modalita expert non disponibile: modello non ancora testato")
    return as_text({"expert": enabled})
