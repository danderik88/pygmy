"""The App context: the one object that owns the server's shared, mutable state."""
import threading
from dataclasses import dataclass, field


@dataclass(eq=False)
class App:
    """One running Pygmy. While server.py is being split, every older field is also a global there: `cfg` is `server.CFG`."""

    cfg: dict = field(default_factory=dict)
    links: dict = field(default_factory=dict)  # alias -> PrinterLink or MoonrakerLink
    # The server module, for what ha/ calls and has not moved out of server.py yet (`app.server.set_light`).
    # Looked up at each call; every stage shortens the list, the last one drops the field.
    server: object = None

    # Set at startup; None (False) until then, or for good without control mode.
    db: object = None         # LockedDB
    db_path: str = None       # state.db, for threads that open their own connection
    ha: object = None         # ha.mqtt.HaBridge
    instance_id: str = None   # ha.bridge.instance_id without a database; with one it is a settings row
    announcer: object = None  # announce.Announcer: Pygmy on the local network, for the integration
    notifier: object = None   # notify.Notifier
    spaghetti_running: bool = False

    acc: object = None        # tools.accessories.AccessoryLink

    # Per request, one value per HTTP thread.
    app_call: threading.local = field(default_factory=threading.local)
    request: threading.local = field(default_factory=threading.local)

    # In-memory caches and watches: a restart forgets them on purpose. server.py documents each shape.
    axes: dict = field(default_factory=dict)
    watches: dict = field(default_factory=dict)
    feeds: dict = field(default_factory=dict)
    printer_files: dict = field(default_factory=dict)
    photos: dict = field(default_factory=dict)
    previews: dict = field(default_factory=dict)
    objects_cache: dict = field(default_factory=dict)
    skipped: dict = field(default_factory=dict)
    last_state: dict = field(default_factory=dict)
    power_watch: dict = field(default_factory=dict)  # alias -> {"idle_since", "seen_print", "cut_at", "why"}: tools/power.py
