"""The spaghetti watch: during a print Obico looks at the camera, a failure may pause the print, never resume it.

The watcher of one print and the call to Obico are in `spaghetti.py`.
"""
import os
import secrets
import sys
import time
from pathlib import Path

import spaghetti
from core import commands, settings
from core.lookup import link_of, printer_id
from core.registry import Registry
from core.schema import as_text, schema
from errors import ToolError
from tools.camera import latest_frame

registry = Registry()


def spaghetti_watch_on(app, alias):
    """Pygmy's own spaghetti alarm (Obico), per printer; on unless the user switched it off in the app."""
    return settings.switch_on(app.db, alias, "pygmy_spaghetti")


def spaghetti_pause_on(app, alias):
    """Pause the print when the alarm turns to failure, per printer; on by default."""
    return settings.switch_on(app.db, alias, "pygmy_spaghetti_pause")


@registry.tool("dismiss_spaghetti",
               "Falso allarme spaghetti: niente avvisi fino alla fine di questa stampa. Solo su richiesta dell'utente.",
               schema(),
               control=True)
def tool_dismiss_spaghetti(app, args):
    printer_id(app.cfg["printers"], args)
    watch = app.watches.get(args["printer"])
    if not watch or watch.print is None:
        raise ToolError("No print is being watched for spaghetti")
    watch.muted = True
    if watch.verdict in ("warning", "failure"):
        watch.verdict = "dismissed"
    return as_text({"printer": args["printer"], "spaghetti": "dismissed until this print ends"})


def note_spaghetti(app, alias, watch):
    """Log every verdict change; keep the frame of each alarm to look at afterwards.
    A failure pauses the print once, when the printer's Pause on spaghetti option is on."""
    print(f"spaghetti {alias}: {watch.verdict} score={watch.score} error={watch.error}", file=sys.stderr, flush=True)
    if watch.verdict in ("warning", "failure") and watch.last_jpeg:
        folder = Path(os.environ.get("STATE_DIRECTORY") or ".") / "spaghetti"
        folder.mkdir(exist_ok=True)
        (folder / f"{alias}-{time.strftime('%Y%m%d-%H%M%S')}-{watch.verdict}.jpg").write_bytes(watch.last_jpeg)
    # watch.paused: None (not tried this print), True (paused), False (tried, the pause did not go through).
    if (watch.verdict == "failure" and not watch.muted and watch.state_of() == "RUNNING"
            and spaghetti_pause_on(app, alias) and getattr(watch, "paused", None) is None):
        watch.paused = True  # at once to the notifier, so its spaghetti alert says the print was paused
        try:  # the same path as the pause tool: Bambu MQTT and Moonraker both
            commands.require_support(app, alias, "pause")
            reply = commands.execute(app, alias, "pause", {}, secrets.token_urlsafe(16))
            watch.paused = reply.get("outcome") == "confirmed"
            if not watch.paused:
                print(f"spaghetti {alias}: pause {reply.get('outcome')}: {reply.get('detail')}", file=sys.stderr, flush=True)
        except Exception as err:  # a failed pause is logged; the alarm still notifies
            watch.paused = False
            print(f"spaghetti {alias}: pause failed: {err}", file=sys.stderr, flush=True)


def test_frame(alias):
    """spaghetti/test-<alias>.jpg in the state folder stands in for the camera while it exists:
    a way to try Pause on spaghetti from afar. Delete the file to go back to the camera."""
    path = Path(os.environ.get("STATE_DIRECTORY") or ".") / "spaghetti" / f"test-{alias}.jpg"
    try:
        return path.read_bytes()
    except OSError:
        return None


def watch_spaghetti(app):
    """During prints, ask Obico about the latest frame every PYGMY_OBICO_INTERVAL_S. Report, and pause
    on a failure when the printer's Pause on spaghetti option is on. Never resume."""
    def state_of(alias):
        return str(link_of(app.links, alias).snapshot().get("state") or "").upper()

    def detect(jpeg):
        url = f"{app.cfg['obico_frame_base']}/obico/{spaghetti.stash(jpeg)}.jpg"
        return spaghetti.ask_obico(app.cfg["obico_url"], app.cfg["obico_token"], url)

    while True:
        for alias in list(app.links):
            if not spaghetti_watch_on(app, alias):
                app.watches.pop(alias, None)
                continue
            watch = app.watches.setdefault(alias, spaghetti.Watch(
                lambda a=alias: state_of(a), lambda a=alias: test_frame(a) or latest_frame(app, a), detect, app.cfg["obico_sensitivity"],
                lambda a=alias: link_of(app.links, a).snapshot().get("progress")))
            before = watch.verdict
            try:
                watch.tick()
                if watch.verdict != before:
                    note_spaghetti(app, alias, watch)
            except Exception as err:  # The next round tries again.
                print(f"spaghetti {alias}: {err}", file=sys.stderr, flush=True)
        time.sleep(app.cfg["obico_interval_s"])
