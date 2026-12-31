"""Startup: what the environment says, the printer links, the background threads, the listeners.

The only module of core/ that imports the areas; no area may import it.
"""
import os
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import fetch
import library
import onboard
import slicer
from core import db, settings
from ha import bridge as ha_bridge
from tools import devices, orca, power, print_start, printers, requests, spaghetti


def _background(target, *args):
    threading.Thread(target=target, args=args, daemon=True).start()


def main(app, handler, stream_handler):
    """Read the environment, start the links and the background threads, then serve until the process ends.
    `handler` answers the main address, `stream_handler` the LAN and loopback ones."""
    env = os.environ
    tokens = settings.parse_pairs(env["PYGMY_MCP_TOKENS"])
    if any(len(token) < 32 for token in tokens.values()):
        sys.exit("PYGMY_MCP_TOKENS: ogni token deve avere almeno 32 caratteri")
    bind, port = env["PYGMY_MCP_BIND"], int(env.get("PYGMY_MCP_PORT", "8765"))
    app.cfg.update(
        printers={},
        tokens=tokens,
        control=env.get("PYGMY_MCP_CONTROL") == "1",
        port=port,
        public_url=settings.env_public_url(env),
        local_url=f"http://{bind}:{port}",
        orca_wake_url=env.get("PYGMY_ORCA_WAKE_URL"),
        orca_wake_token=env.get("PYGMY_ORCA_WAKE_TOKEN", ""),
        stream_token=env.get("PYGMY_STREAM_TOKEN", ""),
        loopback_port=int(env.get("PYGMY_LOOPBACK_PORT", "8767")),
        obico_url=env.get("PYGMY_OBICO_URL", ""),
        obico_token=env.get("PYGMY_OBICO_TOKEN", ""),
        obico_sensitivity=env.get("PYGMY_OBICO_SENSITIVITY", "medium"),
        obico_interval_s=float(env.get("PYGMY_OBICO_INTERVAL_S", "10")),
        # Where Obico fetches each frame from. Docker: its own container reaches the host as host.docker.internal.
        obico_frame_base=env.get("PYGMY_OBICO_FRAME_BASE") or f"http://{env.get('PYGMY_LAN_BIND')}:{env.get('PYGMY_LAN_PORT', '8766')}",
    )
    if app.cfg["control"]:
        app.cfg["profiles"] = env["PYGMY_MCP_PROFILES"]
        # STATE_DIRECTORY comes from StateDirectory= in the systemd unit.
        app.db_path = str(Path(env["STATE_DIRECTORY"]) / "state.db")
        db.open_db(app, app.db_path)
        library.setup(env.get("PYGMY_FILES_DIR") or str(Path(env["STATE_DIRECTORY"]) / "files"))
        db.migrate_blobs(app)
    printers.start_links(app)
    _background(printers.keep_streams, app)
    if app.db is not None:
        _background(print_start.watch_plates, app)
        _background(power.watch_power, app)
    if app.cfg["obico_url"] and env.get("PYGMY_LAN_BIND"):
        _background(spaghetti.watch_spaghetti, app)
        app.spaghetti_running = True
    else:
        print("spaghetti detection is NOT running: set PYGMY_OBICO_URL and PYGMY_LAN_BIND", file=sys.stderr, flush=True)
    ha_bridge.start_ha(app)
    devices.start_notify(app)
    _background(onboard.keep_listening)
    _background(printers.keep_scanning_klipper, app)
    _background(printers.watch_profiles, app)
    _background(orca.watch_orca_cloud, app)
    slicer.setup(env.get("PYGMY_SLICER_URL"), env.get("PYGMY_SLICER_SECRET"))
    fetch.setup_thingiverse(env.get("PYGMY_THINGIVERSE_TOKEN"))
    if slicer.configured():
        _background(requests.slice_worker, app)
    # No default bind address: this must be the Tailscale IP, never a wildcard by accident.
    if env.get("PYGMY_LAN_BIND"):
        # Home network listener for Home Assistant: camera stream only, firewalled to HA's address in the CT.
        lan = ThreadingHTTPServer((env["PYGMY_LAN_BIND"], int(env.get("PYGMY_LAN_PORT", "8766"))), stream_handler)
        _background(lan.serve_forever)
    try:  # go2rtc runs on this host and reads the /stream/ source on loopback, whatever the Tailscale bind is.
        local = ThreadingHTTPServer(("127.0.0.1", app.cfg["loopback_port"]), stream_handler)
        _background(local.serve_forever)
    except OSError as err:  # already covered by the main bind (0.0.0.0)
        print(f"loopback listener: {err}", file=sys.stderr, flush=True)
    ThreadingHTTPServer((bind, port), handler).serve_forever()
