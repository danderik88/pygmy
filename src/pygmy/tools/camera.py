"""The camera and the light it needs: the latest frame, the plate photo with its rules, the live view, the chamber light.

The readers of each kind of camera are in `camera.py` and `go2rtc.py`. A photo sent to an agent gets an address that
nobody can guess and that expires with the confirm token.
"""
import secrets
import sys
import time

import camera
import go2rtc
import onboard
from core import commands
from core.lookup import alias_of, link_of, printer_id, read_status
from core.registry import Registry
from core.schema import LIGHT_SWITCH, as_text, image_content, schema
from errors import ToolError
from moonraker_link import MoonrakerLink
from motion import ENVELOPES
from printer_link import check_fingerprint
from tools.printers import envelope_of, model_code

registry = Registry()


# --- Light ---

def set_light(app, pid, on, light=None):
    link = link_of(app.links, alias_of(app.cfg["printers"], pid))
    if light is not None:
        names = [l.get("name") for l in link.snapshot().get("lights") or [] if l.get("name")]
        if light not in names:
            raise ToolError(f"Unknown light '{light}'. Available: {', '.join(names) or 'none'}")
    if not link.command("light", on=on, light=light):
        raise ToolError("Comando luce non partito")


@registry.tool("set_light", "Accende o spegne la luce della camera.", LIGHT_SWITCH, control=True)
def tool_set_light(app, args):
    on = args.get("on")
    if type(on) is not bool:
        raise ToolError("on deve essere true o false")
    light = args.get("light")
    if light is not None and not isinstance(light, str):
        raise ToolError("light deve essere una stringa")
    set_light(app, printer_id(app.cfg["printers"], args), on, light)
    return as_text({"printer": args["printer"], "light": light or "all", "on": on})


LIGHT_POLLS = 8  # Seconds to wait: the real A1 reports the new light state after about 4 s.
LIGHT_SETTLE = 2  # Seconds with the light on before the photo.


def with_light(app, pid, action):
    """Run action with the chamber light on, then restore it. Returns (result, lit).

    lit is False only when switching on could not be confirmed. The light is never touched during a print.
    """
    with app.light_lock:
        raw = read_status(app.links, alias_of(app.cfg["printers"], pid))
        if raw.get("chamber_light") is True:
            return action(), True
        # chamber_light None = no lights_report in the last push: treat as off (the user, dark photo on Alpha)
        if not app.cfg.get("control") or raw.get("state") not in commands.ACTIONS["start"]["from"]:
            why = "control off" if not app.cfg.get("control") else f"state {raw.get('state')}"
            print(f"luce per la foto non accesa: {why}", file=sys.stderr, flush=True)
            return action(), None
        try:
            lit = False
            try:
                set_light(app, pid, True)
                for _ in range(LIGHT_POLLS):
                    time.sleep(1)
                    lit = read_status(app.links, alias_of(app.cfg["printers"], pid)).get("chamber_light") is True
                    if lit:
                        time.sleep(LIGHT_SETTLE)  # the user: the camera needs a moment to show the lit plate
                        break
            except ToolError:
                pass
            return action(), lit
        finally:
            try:
                set_light(app, pid, False)
            except ToolError:
                print("luce non ripristinata", file=sys.stderr, flush=True)


# --- The latest frame ---

def feed_of(app, alias):
    """One camera reader per printer, shared by the app, the photos and the agent."""
    with app.feeds_lock:
        if alias not in app.feeds:
            if isinstance(app.links.get(alias), MoonrakerLink):  # Klipper: the webcam Moonraker knows about
                link = app.links[alias]
                app.feeds[alias] = camera.SnapshotFeed(link.snapshot_url, lambda link=link: camera.exif_orientation(*link.cam_flip))
            elif onboard.camera_kind(model_code(alias)) == "rtsp":
                app.feeds[alias] = camera.Go2rtcFeed(alias)  # no JPEG feed on this firmware: ask go2rtc
            else:
                link = link_of(app.links, alias)
                pin = lambda der: check_fingerprint(link.fingerprint_dir, f"{alias}-cam", der)  # noqa: E731
                app.feeds[alias] = camera.CameraFeed(link.host, link.access_code, check_cert=pin)
        return app.feeds[alias]


def capture_jpeg(app, pid):
    try:
        return feed_of(app, alias_of(app.cfg["printers"], pid)).latest()
    except camera.CameraError as err:
        raise ToolError(f"Camera: {err}") from None


def snapshot_jpeg(app, pid):
    return with_light(app, pid, lambda: capture_jpeg(app, pid))[0]


def latest_frame(app, alias, max_age_s=5.0):
    """The camera's latest frame, pixels already upright for consumers that ignore EXIF (Obico, phones)."""
    try:
        jpeg = feed_of(app, alias).latest(max_age_s=max_age_s)
    except (ToolError, camera.CameraError):
        return None
    # Obico ignores the EXIF Orientation tag: hand it the pixels already turned. Same bytes go to
    # Obico, to spaghetti.stash and to the saved warning frame.
    link = app.links.get(alias)  # the feed just read the webcam list: its cached flip is current, no extra request
    return camera.upright(jpeg, camera.exif_orientation(*link.cam_flip) if isinstance(link, MoonrakerLink) else 1)


# --- The photo of the plate ---

def store_photo(app, jpeg, base=None):
    now = time.time()
    for photo_id in [k for k, v in app.photos.items() if v[0] <= now]:
        del app.photos[photo_id]
    photo_id = secrets.token_urlsafe(24)
    app.photos[photo_id] = (now + commands.TOKEN_TTL_S, jpeg)
    return f"{base or app.cfg.get('public_url') or app.cfg.get('local_url', '')}/photo/{photo_id}"


# What the agent must know to judge the plate from the photo, per model (the camera sees each one differently).
PLATE_COMMON = ("I piatti hanno colori diversi e la superficie puo' avere segni lasciati dalle stampe precedenti: "
                "non sono oggetti, non giudicare dal colore. Se una parte del piatto non si vede o hai un dubbio, la risposta "
                "e' unknown: mostra foto e photo_url all'utente e chiedi a lui.")
PLATE_RULES = {
    "A1": "Decidi dalla foto: clear, occupied o unknown. La A1 e' una bed slinger: il piatto puo' stare in qualsiasi "
          "posizione Y e la scocca scoperta sotto non e' un oggetto. " + PLATE_COMMON,
    # Alpha, 2026-11-12: camera high on the front-left, the whole plate in frame at every Z.
    "P1": "Decidi dalla foto: clear, occupied o unknown. La P1S/P1P e' una CoreXY chiusa: il piatto si muove solo in Z "
          "ed e' sempre tutto inquadrato; la testa e i suoi cavi in alto, il cestello di spurgo dietro e le pareti non sono "
          "oggetti. Se la testa copre una parte del piatto, quella parte non si vede: unknown. " + PLATE_COMMON,
}


def plate_rules(app, pid):
    """pid is CFG's printer id (what the camera calls take), not the alias: find the alias for its model."""
    alias = next((a for a, p in app.cfg["printers"].items() if p == pid), pid)
    return PLATE_RULES["P1"] if envelope_of(app, alias) is ENVELOPES["P1"] else PLATE_RULES["A1"]


def plate_shot(app, pid):
    """Plate photo with its url and rules, as plate_photo returns it."""
    jpeg, lit = with_light(app, pid, lambda: capture_jpeg(app, pid))
    reply = {"photo_url": store_photo(app, jpeg), "regole": plate_rules(app, pid)}
    if lit is False:
        reply["avviso"] = "luce non confermata: la foto puo' essere scura, in dubbio la risposta e' unknown"
    return jpeg, reply


def shot_parts(app, pid):
    if getattr(app.app_call, "on", False):
        return [], {}
    jpeg, photo = plate_shot(app, pid)
    return [image_content(jpeg)], photo


# --- Tools ---

@registry.tool("camera_snapshot", "Foto della camera. Da usare solo se l'utente la chiede esplicitamente.", schema())
def tool_camera_snapshot(app, args):
    pid = printer_id(app.cfg["printers"], args)
    jpeg, lit = with_light(app, pid, lambda: capture_jpeg(app, pid))
    return [image_content(jpeg)] + (as_text({"avviso": "luce non confermata: la foto puo' essere scura"}) if lit is False else [])


@registry.tool("plate_photo", "Foto del piatto per decidere se e' libero. Segui le regole nella risposta.", schema())
def tool_plate_photo(app, args):
    jpeg, reply = plate_shot(app, printer_id(app.cfg["printers"], args))
    return [image_content(jpeg)] + as_text(reply)


@registry.tool("camera_webrtc", "", control=True, app_only=True)
def tool_camera_webrtc(app, args):
    """The answer SDP for the app's live view, from go2rtc."""
    printer_id(app.cfg["printers"], args)
    alias = args["printer"]
    if onboard.camera_kind(model_code(alias)) != "rtsp":
        raise ToolError("This printer has no video stream")
    offer = args.get("offer")
    if not isinstance(offer, str) or not offer:
        raise ToolError("Missing offer")
    try:
        return as_text({"answer": go2rtc.webrtc_answer(alias, offer)})
    except Exception:  # go2rtc down or refusing: the app falls back to JPEG
        raise ToolError("Video stream unavailable") from None
